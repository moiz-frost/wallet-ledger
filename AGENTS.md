# AGENTS.md — Event-Driven Wallet & Ledger Platform

Guidance for AI agents and engineers working in this repository. **Read this fully before writing
code.** It encodes the architecture, the data model, and the invariants that MUST NOT be violated.
This is a financial system: correctness and auditability beat cleverness and completeness.

---

## 1. What we're building

A production-grade backend for a wallet & ledger platform that processes **transfers between accounts
asynchronously**, with strict financial correctness, idempotency, auditability, and failure recovery.

Core capabilities: create account · get balance · initiate transfer (async, idempotent, returns a job
id) · get transfer status · ledger/transaction history. Money moves via a **double-entry ledger**,
never by mutating a balance directly.

Scope for now: **same-currency account-to-account transfers** (no FX) + a manual admin **topup** to fund
accounts. Withdrawals, fees, and notifications are out of scope (designed-for, not built).

---

## 2. Tech stack

| Concern | Choice |
|---|---|
| Language / framework | Python, **Django + Django REST Framework** |
| Database | **PostgreSQL** (one DB, single schema — one domain) |
| Async workers | **Celery** |
| Broker / cache | **Redis** |
| Scheduling | **django-celery-beat** (relay, sweeper, reconciliation) |
| Auth | DRF Token auth (Django `auth_user` + `authtoken_token`) |
| Tests | pytest + pytest-django + factory_boy |

**Why Django over Flask:** `transaction.atomic()`, `select_for_update()`, migrations, admin, and DRF
serializers map directly onto the hardest requirements (atomic debit+credit, pessimistic locking,
input validation). We lean on framework primitives so we can focus on ledger correctness.

**Celery's job state lives in Redis, not Postgres.** Our `outbox`/`inbox` tables are *our* domain
reliability layer — they are NOT Celery internals. The broker only delivers "go do work"; the DB holds
the truth.

---

## 3. Architecture — single-domain modular monolith, event-driven async

```
apps/
  accounts/   ← accounts + balance/account APIs
  ledger/     ← ledger_entries + the double-entry posting service
  transfers/  ← transfers + transfer API + the async worker
  events/     ← shared infra: envelope, relay, sweeper, publisher, consumer base, outbox/inbox models
  common/     ← auth, base classes, utilities
```

**One Django project, ONE Postgres schema, one domain.** The apps above are *code-organization
modules*, not service boundaries — they MAY reference each other and use foreign keys (e.g.
`transfers` → `accounts`). We dropped hard context boundaries to keep things simple at this scope.

**Events are still first-class — but for async processing + auditability, not service isolation:**
- The transfer is processed **asynchronously** by a worker (brief requirement).
- Every state change emits a domain event via the **outbox** (in the same DB txn), giving a durable,
  ordered **audit trail** ("reconstruct what / when / why") and the brief's required event-driven flow.
- Events are consumed **idempotently** via the **inbox**.

(If a module ever needs to become a real microservice, the event bus is the natural seam — but we do
not pay that cost now.)

---

## 4. Data model (5 tables)

One schema; tables may FK each other freely. Grouped by concern below.

### Accounts & ledger

**`accounts`** — a wallet (`USER`) or bookkeeping account (`SYSTEM`)
| column | type | notes |
|---|---|---|
| `id` | UUID PK | |
| `account_id` | string, UNIQUE | public id |
| `account_type` | enum `USER`/`SYSTEM` | SYSTEM = bookkeeping (e.g. `external_clearing`) for balanced topups |
| `owner_id` | FK → Django user, null for SYSTEM | authorization: caller may only transfer from accounts they own |
| `currency` | char(3) | |
| `status` | enum `ACTIVE`/`FROZEN`/`CLOSED` | |
| `created_at`, `updated_at` | timestamptz | |

**`ledger_entries`** — immutable, append-only double-entry postings (flat: header merged in)
| column | type | notes |
|---|---|---|
| `id` | bigserial PK | monotonic; used for "latest entry" ordering |
| `transaction_id` | UUID | groups the legs of ONE movement |
| `reference` | string | business id = the creating `transfer_id`; **same across the two legs of one movement** (a reversal is a separate transfer, so it carries its own reference; the link lives in `transfers.reverses_transfer_id`) |
| `kind` | enum | `TRANSFER`/`TOPUP`/`REVERSAL`/`ADJUSTMENT` |
| `account_id` | UUID → accounts | |
| `direction` | enum `DEBIT`/`CREDIT` | |
| `amount_minor` | bigint, `CHECK (> 0)` | magnitude, always positive (minor units) |
| `balance_after` | bigint | running balance (in **minor units**) right after this line |
| `is_system` | bool | denormalized from the account — lets the no-overdraft CHECK skip SYSTEM accounts |
| `currency` | char(3) | |
| `created_at` | timestamptz | |
| | | **`CHECK (is_system OR balance_after >= 0)`** ← DB-level no-overdraft floor for USER accounts |

- **Balance is derived, not stored separately:** `balance(account)` = `balance_after` of its **latest
  entry** (index `(account_id, id DESC)`); default 0 if no entries. No `account_balances` table.
- **Sign convention:** `balance = credits − debits`. Transfer = `DEBIT sender` + `CREDIT receiver`.
  Topup = `DEBIT external_clearing (SYSTEM)` + `CREDIT user`.
- **No-overdraft has a DB backstop:** the partial `CHECK (is_system OR balance_after >= 0)` enforces
  non-negative balances for USER accounts at the DB level (SYSTEM accounts may go negative). The in-lock
  service check is the first line; this CHECK is the hard floor; reconciliation verifies it. (Balance is
  derived, so there is no balance *column* to CHECK — the floor lives on `balance_after`.)

### Transfers

**`transfers`** — the saga / job record (FK to `accounts` — single domain)
| column | type | notes |
|---|---|---|
| `id` | UUID PK | |
| `transfer_id` | string, UNIQUE | public id, `txf_…` |
| `idempotency_key` | string, **required** | from the `Idempotency-Key` **header**; reused on retries |
| `sender_account_id` | FK → `accounts` | |
| `receiver_account_id` | FK → `accounts` | |
| `amount_minor` | bigint, `CHECK (> 0)` | |
| `currency` | char(3) | |
| `status` | enum | exactly `PENDING`/`PROCESSING`/`COMPLETED`/`FAILED` (the brief's four) |
| `failure_reason` | string null | `insufficient_funds`, `unknown_account`, `account_frozen`, … |
| `ledger_transaction_id` | UUID null | the ledger movement this row posted |
| `kind` | enum `TRANSFER`/`REVERSAL` | a reversal is **its own row**, not an annotation on the original |
| `reverses_transfer_id` | FK → `transfers` null, **UNIQUE** | set on a `REVERSAL` row → the transfer it undoes; `UNIQUE` = at most one reversal per transfer (reverse idempotency) |
| `attempts` | int default 0 | |
| `created_at`, `updated_at`, `processing_started_at`, `completed_at` | timestamptz | |
| | | **`UNIQUE (sender_account_id, idempotency_key)`** ← the DB-level idempotency backstop |

### Event infrastructure (one shared pair — also the durable audit log)

**`outbox_events`** — events the system emits (written in the SAME txn as the state change).
**Append-only / never purged → doubles as the audit log** the brief asks for (`event_type`, `payload`,
`timestamp`).
| column | type | notes |
|---|---|---|
| `id` | UUID PK | **this is the `event_id`** delivered to consumers |
| `event_type` | string | `TransferRequested`, `TransferProcessing`, `TransferCompleted`, `TransferFailed`, … |
| `aggregate_id` | string | domain id (e.g. `transfer_id`) |
| `payload` | jsonb | event body |
| `status` | enum | `pending → published → confirmed → dead` |
| `attempts` | int | for backoff + give-up |
| `next_attempt_at` | timestamptz | sweeper schedule |
| `created_at`, `published_at`, `confirmed_at` | timestamptz | |

**`inbox_events`** — events a consumer has processed (dedup **and** the ack record)
| column | type | notes |
|---|---|---|
| `event_id` | UUID | the consumed event's id |
| `consumer` | string | handler name (many rows per event_id → fan-out) |
| `processed_at` | timestamptz | |
| | | **PRIMARY KEY (`event_id`, `consumer`)** ← the dedup guarantee |

**Money representation:** always **integer minor units** (fils/cents) in `bigint`. Never float/Decimal
arithmetic on balances. Currency is a separate `char(3)`.

---

## 5. Idempotency — three layers, three boundaries

Duplicates can enter at three places; each has its own guard. The keys are **different values at
different layers** — and **none involve `direction`** (debit + credit are one atomic unit, deduped together).

| # | Boundary | Guards against | Mechanism |
|---|---|---|---|
| 1 | Client → API | client retries the request | `transfers.idempotency_key` (client UUID) + `UNIQUE(sender, idempotency_key)` |
| 2 | Bus → consumer | re-publish / redelivery | `inbox_events` `UNIQUE(event_id, consumer)` |
| 3 | Consumer → money | bug / race | the posting is one atomic txn; optional service check on `reference` |

- **The client generates the idempotency key** (a UUID) and sends it in the **`Idempotency-Key` header**
  (the single source of truth); the view stores it into `transfers.idempotency_key`. The server never
  generates it. It is **mandatory on `POST /transfers`** — reject with `400` if missing. (Topup is a
  deliberate admin op and does NOT require a key; reverse is idempotent via its state guard — see §9.)
- **Duplicate key → replay, not conflict:** on the unique violation, return the **existing** transfer's
  current state (idempotent replay, `200`). We do **not** compare bodies or return `409`; a key reused
  for a different operation simply replays the original — so clients must use a fresh key per transfer.
- **Outbox = at-least-once** (it deliberately re-sends). **Inbox = at-most-once.** Together = exactly-once *effect*.

---

## 6. Concurrency & atomicity — MUST follow exactly

The whole money movement for a transfer is **one atomic local DB transaction** (run by the worker):

```python
with transaction.atomic():
    # 1. lock both accounts in a DETERMINISTIC order (ascending account id) → deadlock-safe
    a, b = AccountX, AccountY  # sorted by id
    Account.objects.select_for_update().filter(id__in=[a, b]).order_by("id")
    # 2. re-check under lock: sender ACTIVE and latest balance_after >= amount
    # 3. write debit + credit legs (same transaction_id, with balance_after)
    # 4. set transfers.status + write outbox(TransferCompleted) — SAME txn
```

- **Lock ordering is always ascending account id.** Never lock by sender/receiver role (that deadlocks
  on concurrent A→B / B→A). This is the bug we explicitly avoid from Mamo.
- **Debit and credit are inseparable** — both committed or neither. A failed posting **rolls back**
  cleanly (nothing to compensate).
- **No-overdraft** is checked in the posting service INSIDE the lock (re-read latest `balance_after`,
  reject if a USER account would go negative; SYSTEM accounts skip it) — AND backed by the partial DB
  `CHECK (is_system OR balance_after >= 0)` on `ledger_entries` (§4) as a hard floor.
- **Zero-sum invariant:** per `transaction_id`, `SUM(credit) == SUM(debit)` — asserted in-lock and verified by reconciliation (§9).
- **Same-currency only (no FX):** reject (`422 currency_mismatch`) unless `request.currency == sender.currency == receiver.currency`, validated before posting.

---

## 7. Event-driven design (outbox / inbox / relay)

**Envelope on the bus:**
```json
{ "event_id": "E1", "type": "TransferRequested", "occurred_at": "...",
  "aggregate_id": "txf_abc", "payload": { ... } }
```

**Lifecycle:**
```
1. Producer:  domain change + outbox row (pending)             ── one DB txn
2. Relay:     pending rows → enqueue Celery task → 'published'  (django-celery-beat)
3. Consumer:  inbox(event_id, consumer) + side-effect
              + mark the outbox row 'confirmed'                 ── one DB txn   ← the ACK
              (re-delivery → inbox PK violation → no-op)
4. Sweeper:   re-publish pending OR published-unconfirmed-past-TTL; max attempts → 'dead'
```

**The ack (single-domain form):** the consumer confirms the event **in-DB** — it marks the outbox row
`confirmed` (by `event_id`) inside its own processing transaction. No reverse message needed. This is
what lets the sweeper re-publish only *unconfirmed* events and skip confirmed ones — so nothing is lost
and nothing is re-sent forever.

**Event types (named per the brief):** `TransferRequested` → `TransferProcessing` →
`TransferCompleted` / `TransferFailed`; plus `TopupCompleted` (topup) and `TransferReversed` (reversal).
All emitted via the outbox in the same txn as the corresponding state change.

**The transfer flow concretely:** `POST /transfers` writes `TransferRequested`; the relay enqueues it;
its consumer side-effect is `process_transfer(transfer_id)`, which claims `PROCESSING` (emitting
`TransferProcessing`), posts the double-entry, and emits `TransferCompleted` or `TransferFailed` — each
in the same txn as the status change.

(On the wire, the envelope's `type` / `occurred_at` / `event_id` are the serialized forms of the
`outbox_events` columns `event_type` / `created_at` / `id`.)

---

## 8. Transfer lifecycle

The worker updates `transfers.status` **directly** and emits the matching event **in the same
transaction**, so status and event are always consistent.

| State | When | Event emitted |
|---|---|---|
| `PENDING` | created; `TransferRequested` written to outbox | `TransferRequested` |
| `PROCESSING` | worker claims the job (PENDING→PROCESSING) under lock | `TransferProcessing` |
| `COMPLETED` | worker posts the double-entry successfully | `TransferCompleted` |
| `FAILED` | worker fails it (insufficient funds, unknown/frozen account) | `TransferFailed` |

```
              claim (lock)             post ok
 PENDING ───────────────────▶ PROCESSING ──────────────▶ COMPLETED
                                   └────────── post fails ──────────▶ FAILED
```

The status API returns **exactly these four** (the brief's vocabulary). A **reversal does not add a
fifth status** — it is a **separate `transfers` row** (`kind=REVERSAL`, linked by `reverses_transfer_id`)
with its own status from the same four; the original transfer stays `COMPLETED` and **untouched**.
Claiming `PROCESSING` in its own committed step means a crash mid-posting leaves a recoverable
`PROCESSING` row for the sweeper.

---

## 9. Failure handling & recovery

| Scenario | Committed? | Resolution | Compensation? |
|---|---|---|---|
| Insufficient funds / frozen / unknown account | no (rollback) | worker emits `TransferFailed` → `FAILED` | No |
| Ledger crashes mid-posting | no (rollback) | re-delivered later, reprocessed safely | No |
| Stuck `PENDING` (crash before publish) | transfer row only | sweeper publishes the outbox row | No |
| Stuck `PROCESSING` (ack lost) | maybe | sweeper re-publishes; inbox dedups | No |
| Event exhausts retries | nothing financial | `dead` → DLQ + alert → manual replay | No |
| **Completed transfer must be undone** (fraud/refund) | money moved | **post a REVERSAL** | **YES** |

- **Sweeper** (django-celery-beat) operates on `outbox_events` (not `transfers`):
  re-publishes `pending` and `published`-unconfirmed-past-TTL rows with exponential backoff
  (`attempts`, `next_attempt_at`); convergence is automatic because the inbox makes re-sends safe.
  Plus an alarm query: any transfer in `PENDING`/`PROCESSING` past a threshold → metric/alert.
- **Dead-letter:** after `max_attempts` → `status='dead'`, stop retrying, **alert**, support manual
  inspect + replay. A financial event ends in a business outcome (`COMPLETED`/`FAILED`) or `dead` —
  **never silently dropped.** (Insufficient funds is a business success that emits `TransferFailed`,
  not a dead-letter.)
- **Reversal (the only true compensation):** triggered deliberately (admin / dispute / fraud / refund).
  It creates a **separate `transfers` row** (`kind=REVERSAL`, `reverses_transfer_id` → the original) and
  posts its own compensating ledger movement (new `transaction_id`, legs swapped: debit the original
  receiver, credit the original sender), emitting `TransferReversed`. **The original transfer is
  immutable — never mutated.** **Idempotency** is the DB constraint `UNIQUE(reverses_transfer_id)` (at
  most one reversal per transfer; a repeat reverse returns the existing reversal). Guard: only a
  `COMPLETED` transfer can be reversed (else `422 invalid_state`). Edge case: if the receiver already
  spent the funds the reversal may push them negative (a **clawback**) — a documented business policy
  decision; reversals may bypass the no-overdraft check.
- **Reconciliation (scheduled, django-celery-beat) — distinct from the sweeper:** the sweeper recovers
  *delivery*; reconciliation verifies *integrity*. It periodically asserts, from `ledger_entries`:
  (1) every account (USER **and** SYSTEM) — `latest balance_after == SUM(credits) − SUM(debits)`;
  (2) every `transaction_id` — `SUM(credit) == SUM(debit)`; (3) **system-wide — `SUM(all balances) == 0`**
  (double-entry conservation: no money created or destroyed). On any mismatch it emits a
  `ledger.discrepancy` metric + alert and writes a report — it **never auto-mutates**. (External/bank
  reconciliation is out of scope — no external money movement here.)

---

## 10. Security

- **Auth:** DRF Token auth. Every endpoint requires a valid token (assignment: "simple API key/token").
- **Authorization:** a caller may only initiate transfers **from accounts they own** (`accounts.owner_id`)
  — prevents IDOR. Validate this server-side; never trust the client's claim of the sender.
- **Input validation:** DRF serializers at the boundary; reject unknown/invalid fields before business
  logic. `amount_minor > 0` is required; the `Idempotency-Key` header is required on `POST /transfers`.
- **No trust on client input.** Amounts are integer minor units; reject unless
  `request.currency == sender.currency == receiver.currency` (same-currency only).
- **Rate limiting / abuse prevention:** DRF throttling (`ScopedRateThrottle`, backed by the Redis cache)
  — a tighter scope on the money endpoints (`POST /transfers`, `/topup`, `/reverse`), keyed on the auth
  token plus a per-IP backstop, returning the `429 rate_limited` envelope. (Key on the verified token,
  not an unverified JWT field — cf. §12.9's Mamo bug.)

### Compliance
- **System of record:** the immutable `ledger_entries` + append-only `outbox_events` (never purged) are
  the audit trail — *what* (kind/direction/amount), *when* (`created_at`), *why* (event payload) —
  reconstructable end to end.
- **Retention/archival:** old ledger/outbox partitions are archived to cold storage (§17), never deleted.
- **Restricted access + maker-checker:** admin `topup`/`reverse` are privileged, captured as events with
  the acting principal; a real deployment adds a second-approver (maker-checker) above a threshold.
- **Data protection:** minimize PII in event payloads; secrets/tokens are never logged.

---

## 11. INVARIANTS — MUST NEVER VIOLATE

1. **Never mutate a balance directly.** Money only moves by writing `ledger_entries` (double-entry). Balance is derived from `balance_after`.
2. **`ledger_entries` is append-only.** Never UPDATE or DELETE a posted entry. Corrections = new compensating entries (REVERSAL).
3. **Debit and credit are one atomic transaction.** Both commit or neither. Per `transaction_id`, debits == credits.
4. **Always lock accounts in ascending id order** under `select_for_update`. Re-check balance/status *inside* the lock.
5. **Every state change emits an event** (via the outbox, same txn) — events are the audit trail + the async mechanism. (Single domain: FKs between tables are fine.)
6. **Every event handler is idempotent** via `inbox_events`. Assume at-least-once delivery; expect duplicates.
7. **Outbox is written in the same transaction as the state change.** Never publish to the bus directly from request/handler code.
8. **`idempotency_key` comes from the `Idempotency-Key` header, mandatory on `POST /transfers`.** A duplicate **replays** the existing transfer (`200`) — no `409`. The `UNIQUE(sender, idempotency_key)` constraint is the final arbiter.
9. **Money is integer minor units.** No floats. No Decimal arithmetic on balances.
10. **A financial event is never silently dropped** — it ends `COMPLETED`/`FAILED` or `dead` (alerted).
11. **Thin views, fat services.** Business logic lives in service functions; views only validate → call a service → serialize. Services raise **domain exceptions**, never HTTP. The worker calls the same services. (See §15.)
12. **All API responses use the standard envelope** (`{data}` on success, `{error:{code,message}}` on failure) via the central exception handler — never hand-formatted. (See §15.)

---

## 12. Mamo techniques & improvements (evidence-backed reference)

This system deliberately copies the strengths and fixes the gaps of Mamo's real production wallet.
Below is the full catalog: each Mamo technique, where it lives in the Mamo codebase, and the stronger
version we build. Extracted from the Mamo monorepo and adversarially verified (every `file:line` was
re-opened and confirmed). **`file:line` paths are relative to the Mamo monorepo root**, and document
*why* our design differs — they are not part of this project.

**Legend:** ✅ = copy as-is · ⚠️ = Mamo gap we beat.

### TL;DR — the one thing to know

Mamo is a real production wallet, but it is **not a textbook double-entry ledger**. Its money model is
a **mutable cached balance** (`account_balances.balance_cents`) **+ hold/escrow column**
(`hold_balance_cents`) **+ an append-only "activities" journal** (credit/debit legs) **+ balance
snapshots** (`balance_histories`), with money moved under **pessimistic row locks inside a DB
transaction**. Pragmatic and battle-tested — but the take-home is graded on *ledger-based / double-entry
accounting*, *PENDING/**PROCESSING**/COMPLETED/FAILED*, and *API-layer idempotency*, the exact three
places Mamo took shortcuts. **Strategy: copy Mamo's bones, fix its gaps** (the gap-fixes are the
"trade-offs / what I'd improve" narrative).

### Copy directly (Mamo's strengths)
1. Hold/escrow balance + compensation (refund on failure) — §12.1
2. Atomic debit+credit under `FOR UPDATE` locks with **lock-then-recheck-status** idempotency — §12.8
3. Integer minor-units money (no floats) — §12.1
4. The `Charge`/`Withdrawal` **state-machine-with-guards-and-lock** lifecycle — §12.7
5. Append-only activities journal + mandatory who/why on adjustments — §12.5
6. Event producer→consumer flow + rate limiting + boundary input-validation contracts — §12.6, §12.9

### Beat Mamo on these (its real gaps = our differentiation)
1. **True double-entry `ledger_entries`** with balance derived, not a mutable column — §12.1
2. **Unique DB constraint on idempotency key** + rescue-on-conflict (Mamo has *none*) — §12.2
3. **Explicit `PROCESSING` state** claimed under lock (Mamo skips it on `Transfer`) — §12.7
4. **Ack-after-process + transactional outbox** (Mamo acks-before-process → loses messages on crash) — §12.3, §12.6
5. **DLQ + death handler that alerts** for exhausted money jobs (Mamo's DLQ is inert) — §12.10
6. **Deterministic lock ordering + retry-on-deadlock** — §12.8
7. **DB `CHECK (balance_after >= 0)` for USER entries** (balance is derived, so the floor sits on the entry, not a column) — §12.8
8. **Ledger reconciliation job** (invariant check), not just a timeout sweep — §12.10

### 12.1 Data Modelling
| Mamo technique | Evidence | Better version |
|---|---|---|
| **Hold/escrow balance** (`balance_cents` + `hold_balance_cents`; reserve→release/refund) — prevents double-spend during async. ✅ | `customer-app-backend/app/models/account_balance.rb:50-73` | We don't use holds (single-phase posting); back no-overdraft with a DB `CHECK` on `balance_after` (Mamo only guards in Ruby). |
| **Mutable cached balance** — source of truth is the column, not entries. ⚠️ | `customer-app-backend/app/models/account_balance.rb:98-110`, `db/schema.rb:18-28` | Derive balance from immutable entries; cache is rebuildable. (We use `balance_after` on entries.) |
| **Quasi-double-entry via `Activity`** (direction enum, two legs per transfer). | `customer-app-backend/app/models/activity.rb:137`, `app/services/transfer_service.rb:171-196` | Real double-entry: shared `transaction_id`, enforce `SUM(legs)==0`, polymorphic source (Mamo TODO `MPA-2422` at `activity.rb:115`). |
| **Money as integer minor units** via money-rails `monetize` — no floats. ✅ | `customer-app-backend/app/models/account_balance.rb:34`, `config/initializers/money.rb` | Copy it; guard non-2-decimal currencies (JOD=3, JPY=0). |
| **Append-only balance snapshots** (`balance_histories`). | `customer-app-backend/app/models/account_balance.rb:112`, `db/schema.rb:247` | Stores resulting balance, not deltas, and is soft-deletable; we store `balance_after` per immutable entry. |
| **Per-domain transaction tables** (no unified ledger); m2p has immutable `original_id` reversal-linkage. | `engines/m2p/app/models/m2p/transaction.rb:28` | One canonical ledger; reversals = new compensating entries (we kept this instinct). |

### 12.2 Idempotency
| Mamo technique | Evidence | Better version |
|---|---|---|
| **Shared `IdempotencyKeyable` concern**, 24h windowed lookup. | `customer-app-backend/app/models/concerns/idempotency_keyable.rb`, `app/models/transfer.rb:48` | 24h TTL means a day-2 retry creates a 2nd transfer; we use a mandatory client key + a hard unique constraint. |
| **API-layer SELECT-before-INSERT gate.** ⚠️ | `customer-app-backend/app/concepts/api/v2/transfers/operation/create.rb:77-152` | Non-atomic → concurrent duplicates both insert. We add `UNIQUE` + rescue-on-conflict. (Method even misspelled `idempotancy_check`.) |
| **DB indexes on `idempotency_key` are NON-unique** — zero DB enforcement (grep-verified). ⚠️ | `customer-app-backend/db/schema.rb:1032`, migration `20191115142333_create_transfers.rb:19` | `UNIQUE (sender_account_id, idempotency_key)` — make the DB the final arbiter. |
| **Withdrawals replay prior resource with HTTP 409.** | `customer-app-backend/app/controllers/api/v2/withdrawals_controller.rb:5,68,81` | Prefer returning 200/201 with the original response on replay. |

### 12.3 Asynchronous Processing
| Mamo technique | Evidence | Better version |
|---|---|---|
| **Sidekiq** (6.5.8) with latency-tiered queues (now/soon/later/eventually). | `customer-app-backend/config/sidekiq.yml` | Dedicate a capacity-reserved queue to money-movement so it isn't head-of-line blocked. |
| **Event-driven Google Pub/Sub** path (initiate→topic→listener→debit/credit). | `customer-app-backend/app/services/business_transfer_initiate_service.rb`, `app/lib/pubsub_workers/base.rb` | ⚠️ Consumer acks **before** `perform` (`base.rb:53`) → message lost on crash. Ack **after** success + idempotent consumer. |
| **HTTP 202 + scheduled poller** (`perform_in(10.minutes)`). ✅ | `customer-app-backend/app/concepts/api/v2/cards/operation/charge_and_transfer.rb` | Webhook-driven finalize + bounded exponential-backoff poller. |
| **Plain `Sidekiq::Worker`** (`ApplicationJob` empty; deadlock retry commented out). | `customer-app-backend/app/jobs/application_job.rb` | Enable retry-on-deadlock with backoff. |

### 12.4 Failure Handling & Resilience
| Mamo technique | Evidence | Better version |
|---|---|---|
| **Hold-balance compensation** (reserve→release/refund) = SAGA-style. ✅ | `customer-app-backend/app/models/account_balance.rb:50-73` | Add DB `CHECK` invariant. |
| **Scheduled reconciliation sweep** for stuck pending transfers. ✅ | `customer-app-backend/app/workers/find_outdated_transfers_worker.rb`, `app/queries/transfers/outdated_query.rb`, `app/workers/refund_transfer_worker.rb` | ⚠️ Only sweeps `link`/`nearfield` — crashed `direct` transfer's hold never reclaimed; `pluck(:id)` can double-enqueue. Sweep any pending past timeout; use `FOR UPDATE SKIP LOCKED`. |
| **Idempotent card-reversal worker** (locks + raise-to-retry, dedup). | `common-m2p-engine-gem/lib/m2p/workers/m2p/reversal_handler_worker.rb:8,26`, `customer-app-backend/app/services/mamo_cards/hooks/reversal.rb:23` | Add `sidekiq_retries_exhausted` death handler that pages — a stuck reversal = double-charge. |
| **Bounded timeouts** on external bank/card HTTP. ✅ | `customer-app-backend/app/services/mamo_banking_service/client.rb:82,90` | **No circuit breaker anywhere** — add one (Stoplight/Semian). |
| **Insufficient balance via status flag** + reason in metadata. ⚠️ | `customer-app-backend/app/services/transfer_service.rb:75,98,188`, `app/models/account_balance.rb:102` | **Verified bug:** insufficient raises `ActiveRecord::Rollback`, not caught by `rescue RecordInvalid` → stays `pending`, not `failure`. Map cleanly to FAILED. |

### 12.5 Auditability
| Mamo technique | Evidence | Better version |
|---|---|---|
| **PaperTrail versioning** on 21 models (whodunnit + admin groups). | `customer-app-backend/app/models/account.rb:92`, `db/schema.rb:1150` | ⚠️ **Off by default on API/worker path** (`config/initializers/paper_trail.rb:4`) — async money movement isn't versioned. Make the ledger the always-on audit source. |
| **Append-only `activities` journal** per money movement. ✅ | `customer-app-backend/app/models/activity.rb:116`, `app/services/transfer_service.rb:204` | Add NOT-NULL/append-only DB guarantee + polymorphic source. |
| **`balance_adjustments`** with mandatory `admin_user_id` + `reason`. ✅ | `customer-app-backend/app/models/balance_adjustment.rb:55,81`, `db/schema.rb:230` | Structured reason enum + maker-checker over a threshold. |
| **`fraud_events`** append-only fraud-decision audit. | `customer-app-backend/app/models/fraud/event.rb:24` | Capture rule/model version for reproducibility. |

### 12.6 Event-Driven Architecture
| Mamo technique | Evidence | Better version |
|---|---|---|
| **Pub/Sub publish on state change** + `Events::Base` envelope. ⚠️ | `customer-app-backend/app/services/business_transfer_initiate_service.rb:16`, `app/models/events/base.rb:24` | **No transactional outbox** — publish inside the AR txn can rollback-after-publish / commit-without-publish. Use the outbox pattern. |
| **Pub/Sub subscriber finalizes the ledger.** | `customer-app-backend/app/services/business_transfer_process_service.rb:13,50` | At-most-once ack; `publish_async` swallows failures. Ack after process; sync publish for money events. |
| **Inbound webhooks → event pipeline** with stale-event guard. | `customer-app-backend/app/controllers/api/v2/identification_callbacks_controller.rb:17` | Second-resolution guard mis-orders; carry a monotonic sequence; persist raw events for dedup/replay. |

### 12.7 Transfer Lifecycle / State
| Mamo technique | Evidence | Better version |
|---|---|---|
| **`Transfer` status is a plain enum** (`pending`→`success`/`failure`), mutated inside the locked txn — **no `PROCESSING`, no guards**. ⚠️ | `customer-app-backend/app/models/transfer.rb:74,93`, `db/schema.rb:1012` | Add an explicit `processing` state **claimed under lock** + `processing_started_at` for crash recovery. |
| **AASM state machine exists** on `Charge`/`Withdrawal`/`Topup` (`requires_lock`, guards, callbacks). ✅ | `customer-app-backend/app/models/charge.rb:82-122`, `app/models/withdrawal.rb:95-123` | Copy onto the transfer model: guarded `process`, lock, after-commit event hooks. |
| Status stored as bare smallint. | `customer-app-backend/db/schema.rb:1012` | Native enum / CHECK so invalid status is impossible at the DB. |

### 12.8 Concurrency & Atomicity
| Mamo technique | Evidence | Better version |
|---|---|---|
| **Atomic debit+credit** = DB txn + `lock!`/`with_lock` (FOR UPDATE) on both balances. ✅ | `customer-app-backend/app/services/transfer_service.rb:171-200` | ⚠️ Locks by **role** (deadlock-prone on A→B/B→A). Lock by ascending account id + retry-on-deadlock. |
| **Lock-then-recheck status guard** (re-reads `pending?` under lock). ✅ | `customer-app-backend/app/services/transfer_service.rb:142`, `app/services/topup_account_service.rb:13` | Copy it; add the explicit PROCESSING state. |
| **In-memory underflow guards** (`raise ActiveRecord::Rollback`). | `customer-app-backend/app/models/account_balance.rb:102` | Add DB `CHECK`. Verified: zero CHECK constraints, zero `lock_version` repo-wide. |
| **Unlocked pre-check** of balance before the lock (card auth). ⚠️ | `customer-app-backend/app/services/mamo_cards/hooks/authorization.rb:52,102` | Stale read → two auths can both pass then overdraw. Re-read balance inside the lock. |
| **Pessimistic row locks only** (no optimistic/advisory/distributed). | `customer-app-backend/app/services/transfer_service.rb:200` | Fine; document the single-primary scaling ceiling + SERIALIZABLE option. |

### 12.9 Security & Auth
| Mamo technique | Evidence | Better version |
|---|---|---|
| **Bearer-token auth** with dual JWT (HS256 + RS256), algo pinned, issuer/audience/revocation checked. | `customer-app-backend/app/controllers/api/v2/api_controller.rb:14,55,77`, `lib/auth/token.rb:49,67` | Simple token suffices here; note HS256 symmetric secret → prefer RS256 + JWKS rotation. |
| **Per-action authorization (Pundit)** + tenant-scoped queries (IDOR prevention). ✅ | `customer-app-backend/app/controllers/api/v2/api_controller.rb:30` | Add fail-closed `verify_authorized`. |
| **dry-validation contracts** — typed coercion + allowlists, fail-closed. ✅ | `customer-app-backend/app/concepts/api/v2/cards/schema/charge_and_transfer.rb:12` | ⚠️ `Transfer` create has **no** contract (unlike `BusinessTransfer`). Validate `idempotency_key` + `amount` at the boundary. |
| **HMAC-SHA256 webhook verification.** ⚠️ | `customer-app-backend/app/lib/veriff/payload_security_check.rb:42` | `casecmp(...).zero?` is **not constant-time** → use constant-time compare + timestamp/nonce. |
| **rack-attack rate limiting** (exponential login backoff). ✅ | `customer-app-backend/config/initializers/rack_attack.rb:70,96,104` | ⚠️ Keys on **unverified** `JWT.decode(token,nil,false)['sub']` (forgeable). Add per-IP backstop. |

### 12.10 Scaling & Bonus
| Mamo technique | Evidence | Better version |
|---|---|---|
| **Stuck-transfer recovery sweep.** | `customer-app-backend/app/workers/find_outdated_transfers_worker.rb` | Time-based, not true reconciliation. Add periodic `balance == SUM(entries)` invariant check + discrepancy report. |
| **Pub/Sub dead-letter topic** with delivery cap (Terraform). | `common-terraform/payments/production/cloud_pubsub.tf:44` | ⚠️ Inert — consumer acks-before-process and nothing alerts on DL depth. Fix ack order + DLQ consumer that pages + replays. |
| **Sidekiq priority queues + per-subscriber K8s deploys.** | `customer-app-backend/infra/k8s/helm/chart/templates/deployments/pubsub_workers.yaml` | Static (`worker:1` prod). Use KEDA HPA on queue depth + PodDisruptionBudget. |
| **Sentry + lograge structured logs + gated Sidekiq Web UI.** ✅ | `customer-app-backend/config/initializers/sentry.rb`, `config/initializers/lograge.rb` | No metrics/APM in this repo. Emit domain counters (transfers.completed/failed, ledger.discrepancy, queue latency, DLQ depth). |

### Verification notes
All techniques were re-checked by adversarial verifiers that re-opened each `file:line`; every core
claim held. Corrections folded in: Sidekiq **6.5.8** (Gemfile pins `~> 6.5.7`); `OutdatedQuery` is in
`app/queries/` (not `app/lib/`); `account_balances` table at `schema.rb:18-28`; `with_lock` in
`reversal.rb` opens at line 23 (credit at 44); the `Negative balance` raise is at
`account_balance.rb:102`.

---

## 13. Dev workflow & skills

> _Scaffolding TBD._ Expected: `docker compose up` (web + worker + beat + postgres + redis);
> `pytest`; `celery -A app worker`; `celery -A app beat`.

**Skills to apply during the build** — vendored into [`.claude/skills/`](.claude/skills) (copied from their source repos; 12 installed):
| Skill | Applied to |
|---|---|
| `django-patterns` | project structure, the service layer (§15) |
| `database-migrations` | models, migrations, DB constraints |
| `django-tdd` | tests-first for ledger / idempotency / concurrency logic |
| `django-verification` | verifying behavior (concurrency, crash recovery) |
| `django-security` | auth, input validation, no-trust-on-client |
| `django-celery` | Celery worker + beat setup |
| `redis-core` · `redis-security` | Redis data modeling + hardening (broker/cache) |
| **redis-celery** *(custom — see `.claude/skills/`)* | Celery↔Redis glue: broker/backend config, `acks_late`, visibility timeout, beat, DLQ |
| `docker-patterns` · `docker-expert` · `multi-stage-dockerfile` | Dockerfile + docker-compose (web/worker/beat/postgres/redis) |

> Provenance: `affaan-m/everything-claude-code` (django-*, database-migrations, docker-patterns),
> `redis/agent-skills` (redis-core, redis-security), `sickn33/antigravity-awesome-skills` (docker-expert),
> `github/awesome-copilot` (multi-stage-dockerfile). The skills.sh slugs `redis-development` and
> `redis-patterns` don't exist in the source repo (stale) and were **not** installed — `redis-core` + the
> custom `redis-celery` cover that ground.

**Observability (planned — implement in the build phase, not design-only):** structured JSON logs with
correlation ids (`transfer_id` / `event_id`); domain counters/gauges emitted from the service layer +
worker — `transfers.completed` / `transfers.failed`, `outbox.pending` depth, `outbox.dead` depth,
processing latency, `ledger.discrepancy`; errors to Sentry. **Rate limiting** uses DRF's
`ScopedRateThrottle` (Redis-backed) — see §10.

---

## 14. API surface

All under `/api/v1`. `Authorization: Token <token>` on every endpoint. The `Idempotency-Key` header is
**required on `POST /transfers`** (topup is a deliberate admin op; reverse is idempotent via its guard).
All responses use the §15 envelope.

| Method | Path | Purpose | Auth | Returns |
|---|---|---|---|---|
| `POST` | `/accounts` | create account | user | sync `201` |
| `GET` | `/accounts/{id}/balance` | current balance | owner | sync `200` |
| `GET` | `/accounts/{id}/ledger` | ledger history (paginated) | owner | sync `200` |
| `POST` | `/accounts/{id}/topup` | fund from SYSTEM account | admin | sync `201` |
| `POST` | `/transfers` | initiate transfer (idempotent) | user | **async `202`** |
| `GET` | `/transfers/{id}` | transfer status | party | sync `200` |
| `POST` | `/transfers/{id}/reverse` | reverse a completed transfer (creates a `REVERSAL` row) | admin | sync `201` |

Only the **core transfer** is async (brief requirement). `topup`/`reverse` are synchronous admin
operations that call the **same posting service** and emit audit events.

**Key response shapes:**
- `POST /transfers` → **`202`** `{ "data": { "transfer_id": "txf_…", "status": "PENDING" } }` — the poll-able id for `GET /transfers/{id}`.
- `GET /accounts/{id}/balance` → `{ "data": { "account_id", "balance_minor", "currency", "status" } }` (`balance_minor` = the DB `balance_after` of the latest entry, in minor units).
- `GET /accounts/{id}/ledger` → `{ "data": [ { "direction" (DEBIT|CREDIT), "amount_minor", "currency", "balance_after", "reference", "created_at" } ], "meta": { "next_cursor" } }` — carries the brief's required **Debit/Credit + Timestamp + Transaction reference**.
- `POST /transfers/{id}/reverse` → **`201`** `{ "data": { "transfer_id" (the NEW reversal row), "kind": "REVERSAL", "reverses_transfer_id", "status": "COMPLETED", "ledger_transaction_id" } }` — the original transfer is untouched.

**Error codes** per endpoint follow §15; common ones: `400` (missing idempotency key / malformed),
`401`, `403` (not owner/admin), `404` (unknown / not a party), `422` (validation / insufficient funds /
currency mismatch / inactive account / reverse on a non-`COMPLETED` transfer). A duplicate idempotency
key **replays the original** (`200`), not an error.

---

## 15. Code & API conventions

### Service layer (business logic ≠ application logic)
Business logic lives in **service functions/objects**, never in views or serializers (the Mamo pattern):
- `accounts/services.py` — `create_account()`, `get_balance()`
- `ledger/services.py` — `post_double_entry(reference, kind, legs)` (the atomic, locked posting)
- `transfers/services.py` — `initiate_transfer(...)`, `process_transfer(transfer_id)`, `reverse_transfer(...)`
- `events/` — `emit(event_type, aggregate_id, payload)`, relay, sweeper, `mark_confirmed()`

Rules:
- **Thin views:** a DRF view only (1) validates input via a serializer, (2) calls one service function, (3) serializes the result into the standard envelope.
- **Services own** the `transaction.atomic()`, locking, balance checks, and event emission.
- **Services are framework-agnostic:** they raise **domain exceptions**, never return HTTP responses/status codes.
- The **async worker calls the same services** (`process_transfer`) — one business logic, two entry points (API + worker).

### Standard API response envelope
- **Success (2xx):** `{ "data": { ... } }`
- **Failure (4xx/5xx):** `{ "error": { "code": "<machine_code>", "message": "<human>", "details": { } } }`

A single **central DRF exception handler** maps exceptions → this envelope + the correct HTTP status. Views never format errors by hand.

### Canonical error codes → HTTP status
| code | HTTP | raised by |
|---|---|---|
| `bad_request` | 400 | missing `Idempotency-Key`, malformed body |
| `validation_error` | 422 | serializer/field validation (with `details`) |
| `unauthorized` | 401 | bad/missing token |
| `forbidden` | 403 | caller doesn't own the resource |
| `not_found` | 404 | unknown / inaccessible resource |
| `invalid_state` | 422 | reverse on a non-`COMPLETED` transfer (`InvalidStateError`) |
| `insufficient_funds` | 422 | `InsufficientFundsError` |
| `account_inactive` | 422 | `AccountInactiveError` (frozen/closed) |
| `currency_mismatch` | 422 | `CurrencyMismatchError` |
| `rate_limited` | 429 | throttling |
| `internal_error` | 500 | uncaught |

Domain exceptions (`InsufficientFundsError`, `UnknownAccountError`, `AccountInactiveError`,
`CurrencyMismatchError`, `InvalidStateError`, `NotAuthorizedError`) live in `common/` and are mapped to
codes/HTTP centrally — so services stay HTTP-free and responses stay consistent.

---

## 16. Testing strategy

TDD on the money core (per `django-tdd`). `pytest` + `pytest-django` + `factory_boy`. **Concurrency
tests must use a real DB transaction** (`transactional_db` / `TransactionTestCase`) so
`select_for_update` actually engages — the default wrapped-transaction test case masks it.

| Area | What to assert |
|---|---|
| **Ledger posting** | balanced (debits == credits per `transaction_id`); `balance_after` correct; entries immutable |
| **Balance invariant** | after random transfers, every account `balance == SUM(credits) − SUM(debits)` |
| **Reconciliation** | system-wide `SUM(all balances) == 0`; per-`transaction_id` zero-sum; discrepancy → alert, no auto-mutate |
| **Idempotency (API)** | same key twice (sequential **and** concurrent) → exactly one transfer; duplicate key → **replays** the original (`200`), never a 2nd |
| **Idempotency (events)** | redelivered event → inbox dedups → side-effect applied once |
| **Concurrency / no double-spend** | N concurrent transfers, funds for 1 → exactly one `COMPLETED`, rest `FAILED`, balance never negative |
| **Deadlock safety** | concurrent A→B and B→A do not deadlock (deterministic lock order) |
| **Crash recovery** | transfer stuck `PROCESSING` → sweeper recovers; `pending`/unconfirmed outbox → relay/sweeper re-publishes; re-delivery safe |
| **Failure paths** | insufficient → `FAILED(insufficient_funds)`; frozen/unknown → fail; exhausted retries → `dead` + alert |
| **Reversal** | creates a separate `REVERSAL` transfer row + compensating entries; original stays `COMPLETED` & untouched; reverse-twice → `UNIQUE(reverses_transfer_id)` → replays; clawback per policy |
| **API contract** | status codes + envelope shape; `401`/`403`/`404`/`422` per §14/§15 |

### Brief constraints → concrete tests
The brief's "Constraints (Designed to Test You)" each map to a named test (use real threads + `transactional_db`):
- **Concurrent requests** — `test_concurrent_transfers_no_double_spend`: 20 threads POST a 100 transfer from an account funded for exactly 100 → exactly **one** `COMPLETED`, the rest `FAILED(insufficient_funds)`, final balance `0`, never negative. `test_no_deadlock_AB_BA`: concurrent A→B and B→A both complete (deterministic ascending-id lock order).
- **Duplicate requests** — `test_idempotent_transfer_concurrent`: the same `Idempotency-Key` POSTed 5× concurrently → exactly **one** `transfers` row; all 5 responses carry the same `transfer_id`. `test_event_redelivery_once`: the same `TransferRequested` delivered twice → inbox dedups → ledger posted **once**.
- **Worker fails mid-processing** — `test_crash_before_post`: worker claims `PROCESSING` then raises before posting → txn rolls back (no partial entries); the sweeper re-enqueues → exactly one posting. `test_crash_after_post_before_ack`: worker posts then dies before confirming → re-delivery hits the inbox → **no double-post**, ends `COMPLETED`.
- **System remains consistent** — `test_global_invariants_after_workload`: run a randomized mix of concurrent transfers + failures + a reversal, then assert every account `balance == SUM(credits) − SUM(debits)`, **system-wide `SUM(all balances) == 0`**, per-`transaction_id` zero-sum, no negative USER balance, entries immutable. (The reconciliation invariant as a property test — the strongest single proof of correctness.)

Coverage focus is the **money-movement core**, not framework glue. The headline test — *N threads, one
account, funds for exactly one transfer* — is the single most important proof of correctness.

---

## 17. Scaling strategy (design-only — NOT implemented)

> This section is **architecture, not build work** — it's the brief's Design Document "Scaling Strategy".
> Nothing here is coded for the take-home; it documents the production path + trade-offs.

- **Stateless API + workers scale horizontally.** Web pods behind a load balancer; Celery workers scale
  out per queue. The outbox decouples request throughput from processing throughput, so bursts queue
  instead of failing (the `202` + async model absorbs spikes).
- **Worker autoscaling on queue depth** (e.g. KEDA on Celery/Redis queue length) — grow the `money`
  fleet with load, shrink when idle. (Mamo ran a static `worker:1` — a gap.)
- **The DB is the write ceiling.** Ledger posting needs strong consistency + row locks, so writes stay
  on a single primary. Mitigations, in order of escalation:
  - **Read replicas** for balance/ledger/status GETs (read-heavy). Authoritative checks stay on the
    primary under lock; replicas serve display reads (accept small lag).
  - **Hot-account contention:** a few very active accounts serialize on row locks. Keep txns short;
    the SYSTEM clearing account is a topup hotspot → split into multiple clearing sub-accounts.
  - **Partition the append-only tables:** `ledger_entries` grows unbounded → partition by time
    (monthly) or account range, archive cold partitions; prune/archive confirmed `outbox_events` and
    processed `inbox_events` to cold storage (the audit log can live in a warehouse).
  - **Shard by account** when one primary isn't enough: an account's data + its transfers live on one
    shard. The event-driven design + no cross-account joins make this feasible; cross-shard transfers
    become a saga across shards.
- **Redis:** managed/clustered; separate instances for broker vs cache to isolate load.
- **Idempotency + outbox are what make horizontal scale safe** — more workers means more duplicate
  delivery, which the inbox dedups; the outbox guarantees nothing is lost as fan-out grows.
- **Observability drives it:** queue depth, transfer success/fail rate, processing latency, DLQ depth,
  reconciliation discrepancies → feed autoscaling + alerts.

**Trade-off to state explicitly:** we choose **strong consistency** (single-primary, pessimistic locks)
over write throughput — the correct trade for money. Sharding / eventual-consistency is introduced only
when scale genuinely demands it, not pre-emptively.

---

## 18. Key decisions & trade-offs

The full decision log (chosen / rejected alternative / why + trade-off) is the **canonical, graded
narrative in [`DESIGN.md`](DESIGN.md) §8** — keep it there, not duplicated here. The load-bearing
choices, in brief: single-domain monolith (no distributed txn); Celery + Redis (DB is the source of
truth); transactional outbox + inbox (no lost/double events); derived balance (append-only, no drift);
flat `ledger_entries`; no holds; idempotency = `UNIQUE` constraint + replay; synchronous topup/reverse;
**reversal as a separate transfer row**; pessimistic ascending-id locks; strong consistency over
throughput.

**When a decision changes, update `DESIGN.md` §8.**
