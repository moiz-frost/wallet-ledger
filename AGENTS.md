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
| `account_id` | string (indexed) | public id; **uniqueness enforced in app** (no DB unique) |
| `account_type` | enum `USER`/`SYSTEM` | SYSTEM = bookkeeping (e.g. `external_clearing`) for balanced topups |
| `owner_id` | FK → Django user (`db_constraint=False`), null for SYSTEM | authorization: caller may only transfer from accounts they own |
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
| `account_id` | FK → accounts (`db_constraint=False`) | integrity enforced in app |
| `direction` | enum `DEBIT`/`CREDIT` | |
| `amount_minor` | bigint | magnitude, > 0 (**validated by `check_amount_positive` in the ledger validators**, invoked by the posting service — not a DB CHECK) |
| `balance_after` | bigint | running balance (in **minor units**) right after this line |
| `currency` | char(3) | |
| `created_at` | timestamptz | |

- **Balance is derived, not stored separately:** `balance(account)` = `balance_after` of its **latest
  entry** (index `(account_id, id DESC)`); default 0 if no entries. No `account_balances` table.
- **Sign convention:** `balance = credits − debits`. Transfer = `DEBIT sender` + `CREDIT receiver`.
  Topup = `DEBIT external_clearing (SYSTEM)` + `CREDIT user`.
- **No-overdraft is enforced in the posting service, under the account row lock:** re-read the latest
  `balance_after` and reject a USER debit that would go negative (SYSTEM accounts may go negative — the
  bookkeeping counterweight). **By design the DB carries minimal constraints and models stay thin** —
  row-local invariants (amount > 0, owner↔type) live in **pure validators** (`apps/*/validators.py`,
  invoked by the service); stateful rules (no-overdraft, idempotency) in the **service** (currency match
  is a synchronous pre-check before enqueue, not re-checked when posting); FKs use `db_constraint=False`;
  and the *only* retained DB constraints are the idempotency/dedup
  uniques. This
  trades DB-enforced guarantees for write throughput, simpler dumps, and shard-friendliness;
  reconciliation (§9) verifies the money invariants continuously. (Rationale + trade-off in DESIGN §8.)

### Transfers

**`transfers`** — the saga / job record (FK to `accounts` — single domain)
| column | type | notes |
|---|---|---|
| `id` | UUIDv7 PK | public id; doubles as the ledger `reference`; time-ordered so index inserts stay sequential |
| `idempotency_key` | string, **required** | from the `Idempotency-Key` **header**; reused on retries |
| `sender_account_id` | FK → `accounts` (`db_constraint=False`) | |
| `receiver_account_id` | FK → `accounts` (`db_constraint=False`) | |
| `amount_minor` | bigint | > 0, validated in the serializer/service |
| `currency` | char(3) | |
| `status` | enum | exactly `PENDING`/`PROCESSING`/`COMPLETED`/`FAILED` (the brief's four) |
| `failure_reason` | string null | `insufficient_funds`, `unknown_account`, `account_frozen`, … |
| `ledger_transaction_id` | UUID null | the ledger movement this row posted |
| `kind` | enum `TRANSFER`/`REVERSAL` | a reversal is **its own row**, not an annotation on the original |
| `reverses_transfer_id` | FK → `transfers` null (`db_constraint=False`), **UNIQUE** | reverse-idempotency primitive: at most one reversal per transfer |
| `attempts` | int default 0 | |
| `created_at`, `updated_at`, `processing_started_at`, `completed_at` | timestamptz | |
| | | **`UNIQUE (sender_account_id, idempotency_key)`** ← a retained DB constraint (idempotency concurrency primitive) |

### Event infrastructure (one shared pair — also the durable audit log)

**`outbox_events`** — events the system emits (written in the SAME txn as the state change).
**Append-only / never purged → doubles as the audit log** the brief asks for (`event_type`, `payload`,
`timestamp`).
| column | type | notes |
|---|---|---|
| `id` | UUID PK | **this is the `event_id`** delivered to consumers |
| `event_type` | string | `TransferRequested`, `TransferCompleted`, `TransferFailed` (PROCESSING is a status transition, not an emitted event) |
| `aggregate_id` | string | domain id (e.g. `transfer_id`) |
| `payload` | jsonb | event body |
| `status` | enum | `PENDING → PUBLISHED`; `DEAD` after `OUTBOX_MAX_ATTEMPTS` failed publishes |
| `attempts` | int | for backoff + give-up |
| `available_at` | timestamptz | relay backoff schedule |
| `created_at`, `published_at` | timestamptz | |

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

Duplicates can enter at three places; each has its own guard, with **different keys at different
boundaries**.

| # | Boundary | Guards against | Mechanism |
|---|---|---|---|
| 1 | Client → API | client retries the request | `transfers.idempotency_key` (client UUID) + `UNIQUE(sender, idempotency_key)` → replay |
| 2 | Redelivered worker job → ledger | crash-redelivery / double enqueue | `UNIQUE(reference, direction)` on `ledger_entries` → **exactly-once posting** (a duplicate insert raises `IntegrityError` → no-op). *This is what the transfer worker actually uses.* |
| 3 | Bus → future downstream consumer | re-publish / fan-out | `inbox_events` `UNIQUE(event_id, consumer)` — **scaffolding**, not used by the transfer worker |

- **The client generates the idempotency key** (a UUID) and sends it in the **`Idempotency-Key` header**
  (the single source of truth); the view stores it into `transfers.idempotency_key`. The server never
  generates it. It is **mandatory on `POST /transfers`** — reject with `400` if missing. (Topup is a
  deliberate admin op and does NOT require a key; reverse is idempotent via its state guard — see §9.)
- **Duplicate key → replay, not conflict:** on the unique violation, return the **existing** transfer's
  current state (idempotent replay, `200`). We do **not** compare bodies or return `409`; a key reused
  for a different operation simply replays the original — so clients must use a fresh key per transfer.
- **Outbox = at-least-once** delivery; the ledger `UNIQUE(reference, direction)` makes the *posting*
  exactly-once, so the net effect is exactly-once. (The inbox provides at-most-once for *future*
  consumers; it is not on the transfer path today.)

---

## 6. Concurrency & atomicity — MUST follow exactly

The whole money movement for a transfer is **one atomic local DB transaction** (run by the worker):

```python
with transaction.atomic():
    # 1. lock both accounts in a DETERMINISTIC order: a SEPARATE select_for_update().get()
    #    per account id, iterated in Python sorted() order — NOT a single ORDER BY query.
    for aid in sorted([sender_id, receiver_id]):
        locked[aid] = Account.objects.select_for_update().get(id=aid)
    # 2. re-check under lock: sender ACTIVE and latest balance_after >= amount
    # 3. write debit + credit legs (same transaction_id, with balance_after)
    # 4. set transfers.status + write outbox(TransferCompleted) — SAME txn
```

- **Lock ordering is always ascending account id, via separate per-row locks.** Lock each account with
  its own `select_for_update().get(id=...)`, iterating a Python `sorted()` list of ids — NOT a single
  `filter(id__in=[...]).order_by("id") FOR UPDATE` query. Postgres takes row locks during the scan and
  may apply `ORDER BY` only afterward, so a single ordered query does **not** guarantee lock-acquisition
  order and can still deadlock on concurrent A→B / B→A. Sorting in Python guarantees every poster
  acquires locks in the same order. Never lock by sender/receiver role.
- **Debit and credit are inseparable** — both committed or neither. A failed posting **rolls back**
  cleanly (nothing to compensate).
- **No-overdraft** is enforced in the posting service INSIDE the lock (re-read latest `balance_after`,
  reject if a USER account would go negative; SYSTEM accounts skip it). There is **no DB CHECK** — DB
  constraints are minimal by design (§4); reconciliation (§9) verifies the invariant.
- **Zero-sum invariant:** per `transaction_id`, `SUM(credit) == SUM(debit)` — asserted in-lock and verified by reconciliation (§9).
- **Same-currency only (no FX):** a **synchronous pre-check before enqueue** rejects the request unless `request.currency == sender.currency == receiver.currency`. The posting service does **not** re-check currency — it assumes both accounts share one and stamps the debit account's currency onto both legs. (Currently surfaced as `rule_violation`, not a dedicated `currency_mismatch` code.)

---

## 7. Event-driven design (outbox / inbox / relay)

**Envelope on the bus:**
```json
{ "event_id": "E1", "type": "TransferRequested", "occurred_at": "...",
  "aggregate_id": "<transfer uuidv7>", "payload": { ... } }
```

> **⚠️ Target design vs. what's built.** The lifecycle below is the *full* outbox-with-consumer-ack
> model. **What actually ships is in "As implemented" below** and differs deliberately: the relay is
> **fire-and-forget** (marks `PUBLISHED` on enqueue — there is **no `confirmed` status / consumer ack**),
> recovery is the **transfers-table sweeper** (not an outbox re-publisher), exactly-once comes from the
> **ledger `UNIQUE(reference, direction)`**, the **inbox is unused scaffolding**, and only
> `TransferRequested`/`Completed`/`Failed` are emitted (no `TransferProcessing`; topup/reverse not built).

**Lifecycle (target design):**
```
1. Producer:  domain change + outbox row (pending)             ── one DB txn
2. Relay:     pending rows → enqueue Celery task → 'published'
3. Consumer:  inbox(event_id, consumer) + side-effect
              + mark the outbox row 'confirmed'                 ── one DB txn   ← the ACK
              (re-delivery → inbox PK violation → no-op)
4. Sweeper:   re-publish pending OR published-unconfirmed-past-TTL; max attempts → 'dead'
```

**The ack (target design, not yet built):** in the full model the consumer would confirm the event
in-DB — marking the outbox row `confirmed` inside its own processing transaction — so the sweeper
re-publishes only *unconfirmed* events. **As built there is no `confirmed` status**; the transfer path
instead relies on ledger-level idempotency, and the transfers-table sweeper handles recovery.

**Event types:** *emitted today* — `TransferRequested` → `TransferCompleted` / `TransferFailed` (each in
the same txn as the status change). *Designed, not built* — `TransferProcessing` (PROCESSING is only a
status transition), plus `TopupCompleted` and `TransferReversed`.

**The transfer flow concretely:** `POST /transfers` writes `TransferRequested`; the relay enqueues it;
the worker runs `process_transfer(transfer_id)`, which claims `PROCESSING` (a status transition), posts
the double-entry, and emits `TransferCompleted` or `TransferFailed` — each in the same txn as the status
change.

(On the wire, the envelope's `type` / `occurred_at` / `event_id` are the serialized forms of the
`outbox_events` columns `event_type` / `created_at` / `id`.)

### As implemented (current — the ground truth)

Runs on **Celery + Redis** (Redis is the broker):

- **Relay** — `relay_outbox` (`apps/events/tasks.py`), a **Celery-beat** task every 5s (static
  `CELERY_BEAT_SCHEDULE`, not django-celery-beat). Scans `PENDING` outbox rows; for `TransferRequested`
  it enqueues `process_transfer_task` on the **`transfers`** queue, then marks the row `PUBLISHED`
  (a failed publish backs off via `available_at`, then **dead-letters to `DEAD` after
  `OUTBOX_MAX_ATTEMPTS`** with an alert log; `manage.py replay_dead_events` / the admin "replay" action
  requeues). `TransferCompleted`/`TransferFailed` have no consumer yet and are marked `PUBLISHED` as
  audit records.
- **Worker** — `process_transfer_task` → `process_transfer` (`apps/transfers/services.py`): claim
  `PENDING→PROCESSING`, post, finalise `COMPLETED`/`FAILED` + emit the matching outbox event.
  **Exactly-once is ledger-level idempotency** — `UNIQUE(reference, direction)` on `ledger_entries`
  makes the posting exactly-once (a duplicate delivery's insert raises `IntegrityError` → no-op); the
  failure path (no ledger row to dedup) is deduped by a compare-and-set on the transfer status. **No
  transfer-row lock** — the DB constraint elects the single winner, the same idea as the API idempotency
  key one layer down. The account row lock (in `post_double_entry`) still serializes overspend. An
  **unexpected/infra error retries ≤5× with backoff, then dead-letters the transfer to
  `FAILED(processing_error)`** (poison-message cap). The worker does **not** use the inbox.
- **Sweeper** — `sweep_stuck_transfers` (`apps/transfers/tasks.py`), a beat task every 60s. Re-enqueues
  transfers stuck `PENDING`/`PROCESSING` with `ledger_transaction_id IS NULL` past a threshold
  (worker-crash / lost-task backstop). Safe because `process_transfer` is idempotent.
- **Inbox** — `InboxEvent` (composite `(event_id, consumer)` PK) is **scaffolding for future downstream
  consumers** (notifications/reporting) to dedup redelivered events. No consumer is wired yet, so it is
  unused at runtime today.

**Queues:** `transfers` (dedicated money hot-path) + `default` (relay + sweeper), each with its own
worker (`worker-transfers`, `worker-default`) so transfer latency is never blocked by maintenance work.
Scale `worker-transfers` independently.

**Delivery mechanics (why the idempotency guards exist):**
- **`acks_late=True`** — a message is acked only *after* the task returns, so a worker crash mid-task →
  redelivery (**at-least-once**); tasks are idempotent, so redelivery is safe.
- **Redis has no native ack/redelivery.** Celery, via **Kombu** (its transport layer), emulates it: a
  reserved message goes to an "unacked" sorted-set and, if unacked longer than **`visibility_timeout`**
  (3600s), is restored to the queue. `visibility_timeout` must exceed the longest task runtime.
- **No result backend** (`task_ignore_result=True`) — the **DB is the source of truth**; a transfer's
  observable outcome is its row + the outbox audit log, not a Celery result. Worker/queue health comes
  from Flower + metrics.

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
| Ledger crashes mid-posting | no (rollback) | re-delivered later, reprocessed safely (ledger `UNIQUE(reference,direction)`) | No |
| Stuck `PENDING` (crash before publish) | transfer row only | sweeper re-enqueues the transfer | No |
| Stuck `PROCESSING` (crash after claim) | no (rollback) | sweeper re-enqueues; ledger uniqueness prevents a double-post | No |
| Outbox event won't publish | nothing financial | relay caps at `OUTBOX_MAX_ATTEMPTS` → `DEAD` → alert → replay | No |
| Poison worker task (repeated infra error) | no (rollback each try) | retry ≤5× → terminal `FAILED(processing_error)` | No |
| **Completed transfer must be undone** (fraud/refund) | money moved | **post a REVERSAL** (designed, not built) | **YES** |

- **Sweeper (as built)** — `sweep_stuck_transfers` operates on the **`transfers`** table: re-enqueues
  transfers stuck `PENDING`/`PROCESSING` with `ledger_transaction_id IS NULL` past a threshold;
  convergence is automatic because `process_transfer` is idempotent (ledger `UNIQUE(reference,
  direction)`). (The outbox-re-publishing sweeper in §7's *target design* is not built.)
- **Dead-letter (as built):** the relay caps at `OUTBOX_MAX_ATTEMPTS` → `status='DEAD'`, alerts, and
  stops retrying (`manage.py replay_dead_events` / admin action to requeue); the worker retries an
  unexpected error ≤5× then dead-letters the transfer to `FAILED(processing_error)`. A financial event
  ends `COMPLETED`/`FAILED` or `DEAD` — **never silently dropped.** (Insufficient funds is a business
  success that emits `TransferFailed`, not a dead-letter.)
- **Reversal (the only true compensation):** triggered deliberately (admin / dispute / fraud / refund).
  It creates a **separate `transfers` row** (`kind=REVERSAL`, `reverses_transfer_id` → the original) and
  posts its own compensating ledger movement (new `transaction_id`, legs swapped: debit the original
  receiver, credit the original sender), emitting `TransferReversed`. **The original transfer is
  immutable — never mutated.** **Idempotency** is the DB constraint `UNIQUE(reverses_transfer_id)` (at
  most one reversal per transfer; a repeat reverse returns the existing reversal). Guard: only a
  `COMPLETED` transfer can be reversed (else `422 invalid_state`). Edge case: if the receiver already
  spent the funds the reversal may push them negative (a **clawback**) — a documented business policy
  decision; reversals may bypass the no-overdraft check.
- **Reconciliation (distinct from the sweeper):** the sweeper recovers *delivery*; reconciliation
  verifies *integrity*. Implemented in `apps/ledger/reconciliation.py::reconcile()`, run by the
  `reconcile_task` beat job and on demand via `manage.py reconcile`. It asserts, from `ledger_entries`:
  (1) every account — each entry's `balance_after` equals the running signed sum, USER never negative;
  (2) every `transaction_id` — `SUM(credit) == SUM(debit)`; (3) **system-wide — credits == debits**
  (no money created or destroyed). It returns the violations and **never auto-mutates**. (External/bank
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
- **Rate limiting / abuse prevention:** DRF throttling backed by the Redis cache. *Implemented:*
  `TransfersRateThrottle` (a `UserRateThrottle` subclass, scope `transfers`, default 60/min, env-tunable
  via `TRANSFERS_THROTTLE_RATE`) on `POST /transfers`, keyed on the authenticated user and returning the
  `429 rate_limited` envelope (with `Retry-After`). (Key on the verified token/user, not an unverified
  JWT field — a forged `sub` must not dilute another user's limit.) `/topup` and `/reverse` inherit the
  same pattern when built.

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
2. **`ledger_entries` is append-only.** Never UPDATE or DELETE a posted entry. Corrections = new compensating entries (REVERSAL). Enforced by service discipline (the posting service only inserts) and, in production, a restricted DB role (REVOKE UPDATE, DELETE — see `ops/ledger-append-only.sql`) — the thin model carries no guard.
3. **Debit and credit are one atomic transaction.** Both commit or neither. Per `transaction_id`, debits == credits.
4. **Always lock accounts in ascending id order** — a separate `select_for_update().get()` per id in Python `sorted()` order, never a single `ORDER BY … FOR UPDATE` query (which does not guarantee Postgres lock-acquisition order; see §6). Re-check balance/status *inside* the lock.
5. **Every state change emits an event** (via the outbox, same txn) — events are the audit trail + the async mechanism. (Single domain: FKs between tables are fine.)
6. **Every event handler is idempotent** via `inbox_events`. Assume at-least-once delivery; expect duplicates.
7. **Outbox is written in the same transaction as the state change.** Never publish to the bus directly from request/handler code.
8. **`idempotency_key` comes from the `Idempotency-Key` header, mandatory on `POST /transfers`.** A duplicate **replays** the existing transfer (`200`) — no `409`. The `UNIQUE(sender, idempotency_key)` constraint is the final arbiter.
9. **Money is integer minor units.** No floats. No Decimal arithmetic on balances.
10. **A financial event is never silently dropped** — it ends `COMPLETED`/`FAILED` or `dead` (alerted).
11. **Thin views, fat services.** Business logic lives in service functions; views only validate → call a service → serialize. Services raise **domain exceptions**, never HTTP. The worker calls the same services. (See §15.)
12. **All API responses use the standard envelope** (`{data}` on success, `{error:{code,message}}` on failure) via the central exception handler — never hand-formatted. (See §15.)

---

## 12. Engineering principles — patterns we adopt & anti-patterns we avoid

The design distils hard-won patterns from production wallet/ledger systems. This section states the
principles we follow and the failure modes we deliberately design out. The deeper rationale and the
rejected alternatives live in [`DESIGN.md`](DESIGN.md) §8; these principles are realized concretely
across §4–§11 and §16.

### Patterns we adopt
- **No partial state on failure** — a failed money movement commits nothing; corrections are new
  compensating entries, never edits to a posted one.
- **Atomic debit+credit under pessimistic locks**, with a **lock-then-recheck-status** guard so a
  retried or duplicate worker run is a safe no-op.
- **Money as integer minor units** — never floats; the currency scale is explicit.
- **A guarded lifecycle** with an explicit, lock-claimed `PROCESSING` state, so a crashed worker leaves
  a recoverable row for the sweeper.
- **An append-only journal** of every money movement, plus mandatory who/why on manual adjustments.
- **Event producer→consumer flow**, fail-closed input-validation at the boundary, and rate limiting.

### Anti-patterns we avoid
- **Mutating a cached balance column.** Balance is *derived* from immutable entries — provable,
  rebuildable, and drift-free.
- **App-layer-only idempotency** (SELECT-before-INSERT, which races). We enforce a **unique DB
  constraint** and replay the original on conflict.
- **No intermediate state.** A transfer that jumps straight `PENDING → COMPLETED` can't be recovered
  after a mid-flight crash — hence the explicit `PROCESSING` claim.
- **Ack-before-process** (loses messages on crash) and **publishing inside the DB transaction**
  (rollback-after-publish / commit-without-publish). We use a **transactional outbox + ack-after-process**.
- **Role-ordered locking** (deadlocks under concurrent A→B / B→A). We lock in **deterministic
  ascending-id order** and retry on deadlock.
- **Unprotected check-then-act for idempotency.** App-level "check then insert" races under concurrency,
  so we keep one DB `UNIQUE(sender, idempotency_key)` as the concurrency primitive. (Other value/integrity
  checks deliberately live in the app, not the DB — see §4 / DESIGN §8.)
- **Inert dead-letter queues.** Exhausted money jobs land in a `dead` state that **alerts** and supports
  inspect/replay — never a silent drop.
- **Time-based sweeps mistaken for reconciliation.** We run a true ledger-integrity job (per-account,
  per-transaction, and system-wide `SUM == 0`).
- **Audit behind a feature flag.** The immutable ledger + the append-only event log are the always-on
  system of record.

---

## 13. Dev workflow & skills

> Scaffolded — see [README.md](README.md) for the quickstart. `docker compose up` brings up db + redis +
> web (auto-migrates) + `worker-transfers` + `worker-default` + beat; `docker compose exec web pytest`
> runs the suite. OpenAPI docs at `/api/v1/docs`.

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

**Observability:** *Implemented* — a per-request correlation id (`X-Request-ID` middleware, honored from
the client and echoed back) injected into every structured log line via a logging filter; the worker
binds it to the `transfer_id` (Celery's root-logger hijack is disabled) so a transfer is traceable
across API and worker, with lifecycle logs on accept/complete/fail. An **OpenAPI 3 schema + Swagger UI**
(drf-spectacular) is served at `/api/v1/schema` and `/api/v1/docs`. *Planned* — domain metrics
(`transfers.completed` / `transfers.failed`, `outbox.pending` / `outbox.dead` depth, processing latency,
`ledger.discrepancy`) via Prometheus/StatsD, Flower for worker/queue health, and errors to Sentry.
**Rate limiting** — see §10.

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

**Implemented in this build:** `POST /accounts`, `GET /accounts/{id}/balance`,
`GET /accounts/{id}/ledger`, `POST /transfers`, `GET /transfers/{id}`, plus `GET /api/v1/schema`
(OpenAPI 3) and `/api/v1/docs` (Swagger UI). `topup` and `reverse` are designed-for, not built.

**Transfer ids are UUIDv7** (time-ordered), not a `txf_`-prefixed string — the API returns the raw UUID.

**Key response shapes:**
- `POST /transfers` → **`202`** `{ "data": { "transfer_id": "<uuidv7>", "status": "PENDING" } }` — the poll-able id for `GET /transfers/{id}`.
- `GET /accounts/{id}/balance` → `{ "data": { "account_id", "balance_minor", "currency", "status" } }` (`balance_minor` = the DB `balance_after` of the latest entry, in minor units).
- `GET /accounts/{id}/ledger` → `{ "data": { "items": [ { "direction" (DEBIT|CREDIT), "amount_minor", "currency", "balance_after", "reference", "created_at" } ], "next_cursor": <id|null> } }` — keyset-paginated via `?cursor=<next_cursor>`; carries the brief's required **Debit/Credit + Timestamp + Transaction reference**.
- `POST /transfers/{id}/reverse` → **`201`** `{ "data": { "transfer_id" (the NEW reversal row), "kind": "REVERSAL", "reverses_transfer_id", "status": "COMPLETED", "ledger_transaction_id" } }` — the original transfer is untouched.

**Error codes** per endpoint follow §15; common ones: `400` (missing idempotency key / malformed),
`401`, `403` (not owner/admin), `404` (unknown / not a party), `422` (validation / insufficient funds /
currency mismatch / inactive account / reverse on a non-`COMPLETED` transfer). A duplicate idempotency
key **replays the original** (`200`), not an error.

---

## 15. Code & API conventions

### Service layer (business logic ≠ application logic)
Business logic lives in **service functions/objects**, never in views or serializers:
- `accounts/services.py` — `create_account()` (balance is derived from the ledger, not a service call)
- `ledger/services.py` — `post_double_entry(reference, kind, legs)` (the atomic, locked posting)
- `transfers/services.py` — `initiate_transfer(...)`, `process_transfer(transfer_id)`, `dead_letter_transfer(...)` (`reverse_transfer` designed, not built)
- `events/tasks.py` — `relay_outbox` (publish + dead-letter); `transfers/tasks.py` — `sweep_stuck_transfers`; `ledger/reconciliation.py` — `reconcile`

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
| `validation_error` | 422 | DRF serializer/field validation, with `details` (from the handler's DRF branch — not the domain validators) |
| `rule_violation` | 422 | `RuleViolationError` — amount ≤ 0, owner↔type (the shared domain 422; message carries specifics) |
| `unauthorized` | 401 | bad/missing token (`WWW-Authenticate` header preserved) |
| `forbidden` | 403 | caller doesn't own the resource |
| `not_found` | 404 | unknown / inaccessible resource |
| `insufficient_funds` | 422 | `InsufficientFundsError` |
| `rate_limited` | 429 | throttling (`Retry-After` header preserved) |
| `internal_error` | 500 | uncaught |
| `invalid_state` | 422 | *planned* — reverse on a non-`COMPLETED` transfer (today surfaced as `rule_violation`) |
| `account_inactive` | 422 | *planned* — a frozen / closed account (today `rule_violation`) |
| `currency_mismatch` | 422 | *planned* — request/account currency mismatch (today `rule_violation`) |

Domain exceptions live in `common/` and are added **as the features that raise them land** (today:
`InsufficientFundsError`, `RuleViolationError`); authorization and not-found reuse DRF's built-in `PermissionDenied` /
`NotFound`. All are mapped to codes/HTTP centrally — so services stay HTTP-free and responses stay
consistent.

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
| **Idempotency (worker)** | redelivered job → ledger `UNIQUE(reference,direction)` → posted once |
| **Concurrency / no double-spend** | N concurrent transfers, funds for 1 → exactly one `COMPLETED`, rest `FAILED`, balance never negative |
| **Crash recovery** | transfer stuck `PROCESSING` → transfers-table sweeper re-enqueues; re-delivery safe (ledger idempotency) |
| **Dead-letter** | outbox un-publishable → `DEAD` after cap + replay; poison worker task → terminal `FAILED(processing_error)` |
| **Failure paths** | insufficient → `FAILED(insufficient_funds)`; frozen/unknown → fail |
| **API contract** | status codes + envelope shape; `401`/`403`/`404`/`422` per §14/§15 |

### Brief constraints → concrete tests (actual test names)
The brief's "Constraints (Designed to Test You)" map to real tests (concurrency tests use threads + `transactional_db`):
- **Concurrent requests** — `test_concurrent_debits_cannot_double_spend` + `test_ledger_stays_consistent_under_concurrent_transfers`: an account funded for one → exactly **one** `COMPLETED`, the rest `FAILED`, never negative.
- **Duplicate requests** — `test_concurrent_same_idempotency_key_creates_one_transfer`: the same `Idempotency-Key` concurrently → exactly **one** `transfers` row. `test_process_idempotent_on_redelivery` / `test_concurrent_double_process_posts_once`: a redelivered job posts to the ledger **once** (`UNIQUE(reference,direction)`).
- **Worker fails mid-processing** — `test_sweeper_recovers_crashed_processing_transfer`: a transfer stuck `PROCESSING` is re-enqueued and driven to `COMPLETED`; `test_process_transfer_task_dead_letters_poison_message`: a never-clearing error → terminal `FAILED(processing_error)`.
- **System remains consistent** — `test_ledger_stays_consistent_under_concurrent_transfers`: run a randomized mix of concurrent transfers (some fail), then assert `reconcile()` finds no violations (per-account balance consistency, per-`transaction_id` zero-sum, system-wide credits == debits, no negative USER) and money is conserved. (The reconciliation invariant as a property test — the strongest single proof of correctness.)

Coverage focus is the **money-movement core**, not framework glue. The headline test — *N threads, one
account, funds for exactly one transfer* — is the single most important proof of correctness.

---

## 17. Scaling strategy (design-only — NOT implemented)

> This section is **architecture, not build work** — it's the brief's Design Document "Scaling Strategy".
> Nothing here is coded for the take-home; it documents the production path + trade-offs.

- **Stateless API + workers scale horizontally.** Web pods behind a load balancer; Celery workers scale
  out per queue. The outbox decouples request throughput from processing throughput, so bursts queue
  instead of failing (the `202` + async model absorbs spikes).
- **Worker autoscaling on queue depth** (e.g. KEDA on Celery/Redis queue length) — grow the `transfers`
  worker fleet with load, shrink when idle.
- **The DB is the write ceiling.** Ledger posting needs strong consistency + row locks, so writes stay
  on a single primary. Mitigations, in order of escalation:
  - **Read replicas** for balance/ledger/status GETs (read-heavy). Authoritative checks stay on the
    primary under lock; replicas serve display reads (accept small lag).
  - **Hot-account contention:** a few very active accounts serialize on row locks. Keep txns short;
    the SYSTEM clearing account is a topup hotspot → split into multiple clearing sub-accounts.
  - **Partition the append-only tables:** `ledger_entries` grows unbounded → partition by time
    (monthly) or account range, archive cold partitions; archive published `outbox_events` and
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
