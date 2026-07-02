# AGENTS.md - Event-Driven Wallet & Ledger Platform

Implementation contract for engineers/agents in this repo. Read before changing code. It records the
architecture, the data model, and the money rules that MUST NOT be violated. This is a money system:
correctness and auditability beat cleverness. The decision log and rejected alternatives live in
[DESIGN.md](DESIGN.md); this file is the "how it's built + the rules" companion.

## 1. Scope

Process account-to-account transfers **asynchronously** with strict correctness, idempotency,
auditability, and failure recovery. Capabilities: create account, get balance, initiate transfer
(async, idempotent, returns a job id), get transfer status, ledger history. Money moves **only** via a
double-entry ledger, never by mutating a balance. Same-currency only (no FX). Withdrawals, fees, topup,
and reversal are **out of scope** (not built).

## 2. Stack

Python, **Django + DRF**; **PostgreSQL** (one DB, one schema); **Celery + Redis** (broker + rate-limit
cache + idempotency store); DRF Token auth; pytest + pytest-django + factory_boy. We lean on Django
primitives (`transaction.atomic()`, `select_for_update()`, migrations, DRF serializers) so effort goes
into ledger correctness. The **DB holds the truth**; the broker only delivers "go do work".

## 3. Architecture (single-domain modular monolith)

```
apps/
  accounts/   accounts + balance/ledger APIs + create-account service
  ledger/     ledger_entries + the atomic double-entry posting service + reconciliation
  transfers/  transfers + transfer API + async worker + Redis idempotency
  events/     outbox model + relay + sweeper
  common/     envelope, domain exceptions, throttling, observability, shared helpers
```

One project, one schema; apps may reference each other (FKs use `db_constraint=False`). A transfer is
**accepted synchronously** (`202` + id) and **posted asynchronously** by a worker. Every state change
emits a domain event via the **outbox** in the same DB txn -> a durable, ordered audit trail. **The
worker and the API call the same service functions** - one body of business logic, two entry points.

## 4. Data model (5 tables)

**`accounts`** - `id` (`BigAutoField`, internal incremental PK), `account_id` (UUIDv7, **DB-unique**,
server-generated public id), `account_type` (`USER`/`SYSTEM`), `owner_id` (FK user, null for SYSTEM),
`currency` (char3), `status` (`ACTIVE`/`FROZEN`/`CLOSED`), timestamps.

**`ledger_entries`** - immutable, append-only postings. `id` (`BigAutoField`, latest-entry ordering),
`transfer` (FK back to the causing transfer; null for funding/adjustments), `reference` (movement dedup
key = the transfer's `public_id`, or a funding id; same across both entries of a movement), `kind`
(`TRANSFER`/`TOPUP`/`ADJUSTMENT`), `account_id` (FK), `direction` (`DEBIT`/`CREDIT`), `amount_minor`
(bigint), `balance_after` (bigint), `currency`, `created_at`. Constraints: `UNIQUE(reference, direction)`
(ledger-level idempotency) and `CHECK(amount_minor > 0)`.

**`transfers`** - the saga/job record. `id` (`BigAutoField`, internal incremental PK), `public_id`
(UUIDv7, client-facing id - doubles as the ledger `reference`), sender/receiver FKs, `amount_minor`,
`currency`, `status` (exactly `PENDING`/`PROCESSING`/`COMPLETED`/`FAILED`), `kind`, `failure_reason`,
`attempts` (worker retry count), timestamps (`created_at`/`updated_at`/`completed_at`). The ledger links
back via the `ledger_entries.transfer` FK - there is no `ledger_transaction_id` column. **Idempotency
keys live in Redis, not on the row.**

**`outbox_events`** - `id`, `event_id` (UUIDv7), `event_type` (`TransferRequested`/`Completed`/`Failed`),
`aggregate_type` (what the event is about, e.g. `transfer`) + `aggregate_id` (that aggregate's public id -
the audit link back to the transfer), `payload`, `status` (`PENDING -> PUBLISHED`; `DEAD` after
`OUTBOX_MAX_ATTEMPTS`), `attempts`, `available_at`, `created_at`/`published_at`. **Append-only -> the
durable audit log** (what/when/why).

**`reconciliation_runs`** - append-only audit trail of each reconciliation pass: `id`, `created_at`,
`ok`, `violation_count`, `violations` (JSON). Written by `reconcile_task` (beat) and `manage.py
reconcile` via `ReconciliationRun.record(...)` - `reconcile()` itself stays pure.

Key rules:
- **Balance is derived**, not stored: `balance(account)` = `balance_after` of its latest entry (0 if none).
- **Sign convention:** `balance = credits - debits`. Transfer = `DEBIT sender` + `CREDIT receiver`.
  Funding = `DEBIT external_clearing (SYSTEM)` + `CREDIT user`; SYSTEM accounts may go negative (the
  bookkeeping counterweight).
- **Money is integer minor units** (fils/cents). Never float/Decimal on balances.
- **DB constraints are minimal by design** (throughput, simpler dumps, shard-friendly). Kept: the two
  ledger constraints above + `UNIQUE(account_id)`. Everything else is app-enforced: row-local rules
  (amount > 0, owner<->type) in pure validators (`apps/*/validators.py`); stateful rules (no-overdraft,
  currency match) in the service; idempotency in Redis. Reconciliation (§9) verifies the money
  rules continuously.
- **All FKs use `db_constraint=False`** - the account `owner_id` and the `ledger_entries.transfer`
  references are checked in **app code, not by a DB foreign-key constraint**, so the tables stay
  **shard-friendly** (related rows can live on different shards with no cross-shard FK to enforce).

## 5. Idempotency (two layers)

1. **Client -> API:** the client `Idempotency-Key` header -> **Redis `SET NX`, 48h TTL**. Same key +
   same body -> replay the original (`200`); different body -> `409`; still in-flight -> brief wait then
   replay. Required on `POST /transfers` (`400` if missing). Redis is the **sole** dedup store, so
   production must run it with **AOF persistence** (a lost key inside the window could double-create).
2. **Worker -> ledger:** `UNIQUE(reference, direction)` on `ledger_entries` makes the posting
   exactly-once - a redelivered job's insert raises `IntegrityError` -> no-op. The failure path (no
   ledger row) is deduped by a compare-and-set on the transfer status.

## 6. Concurrency & atomicity (MUST follow exactly)

The whole money movement is **one atomic local DB transaction** run by the worker:

```python
with transaction.atomic():
    # 1. lock both accounts in ascending id order: a SEPARATE select_for_update().get()
    #    per id, iterated in Python sorted() order - NOT a single ORDER BY ... FOR UPDATE query.
    for aid in sorted([sender_id, receiver_id]):
        locked[aid] = Account.objects.select_for_update().get(id=aid)
    # 2. re-check under lock: sender ACTIVE and latest balance_after >= amount
    # 3. write DEBIT + CREDIT entries (same reference + transfer FK, with balance_after)
    # 4. set transfers.status + write outbox(TransferCompleted) - SAME txn
```

- **Lock in ascending id order via separate per-row locks.** A single `filter(id__in=[...]).order_by(
  "id") FOR UPDATE` does **not** guarantee lock-acquisition order in Postgres (row locks are taken during
  the scan, before any sort), so it can still deadlock on concurrent A->B / B->A. Sorting the ids in
  Python and locking one at a time guarantees every poster acquires locks in the same order. Never lock
  by sender/receiver role.
- **Debit and credit are inseparable** - both commit or neither; a failed posting rolls back cleanly.
- **No-overdraft** is enforced in the posting service inside the lock (re-read latest `balance_after`,
  reject a USER debit that would go negative; SYSTEM skips it).
- **Zero-sum:** per `reference` (per movement), `SUM(credit) == SUM(debit)`; verified by reconciliation.

## 7. Event-driven pipeline (outbox / relay / sweeper) - as built

- **Outbox** row is written in the **same txn** as the state change (never lost, never published on
  rollback).
- **Relay** (`relay_outbox`, Celery-beat every 5s): scans `PENDING`; for `TransferRequested` enqueues
  `process_transfer_task` on the **`transfers`** queue, then marks the row `PUBLISHED`. A repeatedly
  failing publish backs off, then **dead-letters to `DEAD`** after `OUTBOX_MAX_ATTEMPTS` (alert log;
  `manage.py replay_dead_events` or the admin "replay" action requeues).
- **Worker** (`process_transfer_task` -> `process_transfer`): claim `PENDING -> PROCESSING` (a status
  transition, not an event), post the double-entry, finalise `COMPLETED`/`FAILED` and emit the matching
  event in the same txn. Exactly-once is the ledger `UNIQUE(reference, direction)` (no transfer-row
  lock). An unexpected/infra error retries <=5x with backoff, then **dead-letters the transfer to
  `FAILED(processing_error)`** (poison-message cap).
- **Sweeper** (`sweep_stuck_transfers`, beat every 60s): re-enqueues transfers stuck `PENDING`/
  `PROCESSING` past a threshold (crash / lost-task backstop). Safe because `process_transfer` is
  idempotent (the ledger `UNIQUE(reference, direction)` stops a re-driven job from double-posting).
- **Events emitted:** `TransferRequested` -> `TransferCompleted` / `TransferFailed`. `PROCESSING` is a
  status transition, not an emitted event. There is **no inbox** (a future downstream-consumer inbox +
  consumer-ack lifecycle is a natural next step, not built).
- **Queues:** `transfers` (money hot-path) + `default` (relay/sweeper/reconcile), each with its own
  worker so transfers are never blocked by maintenance; scale `worker-transfers` independently.
- **Delivery mechanics:** `acks_late=True` -> at-least-once (crash mid-task -> redelivery), which is why
  tasks are idempotent. Redis has no native ack; Celery (via Kombu) emulates it with an unacked
  sorted-set + `visibility_timeout` (3600s, must exceed the longest task). `task_ignore_result=True` -
  the DB is the source of truth, not a Celery result.

## 8. Transfer lifecycle

```
              claim               post ok
 PENDING ───────────────▶ PROCESSING ──────────▶ COMPLETED
                              └──────── post fails ────────▶ FAILED
```

Exactly these four states (the brief's vocabulary). The worker sets `status` and emits the matching
event in the same txn, so state and event never diverge.

## 9. Failure handling & recovery

| Scenario | Committed? | Resolution |
|---|---|---|
| Insufficient funds / frozen / unknown account | no (rollback) | worker emits `TransferFailed` -> `FAILED` |
| Worker crashes mid-processing | no (rollback) | task re-delivered; reprocessed safely (ledger `UNIQUE(reference,direction)`) |
| Stuck `PENDING`/`PROCESSING` with nothing posted | transfer row only | sweeper re-enqueues |
| Outbox event won't publish | nothing financial | relay caps at `OUTBOX_MAX_ATTEMPTS` -> `DEAD` -> alert -> manual replay |
| Poison worker task (repeated infra error) | no (rollback each try) | retry <=5x -> terminal `FAILED(processing_error)` |

- **Reconciliation** (`apps/ledger/reconciliation.py::reconcile()`, beat + `manage.py reconcile`) is
  distinct from the sweeper: the sweeper recovers *delivery*, reconciliation verifies *integrity*. It
  asserts, from `ledger_entries`: per-account `balance_after` = running signed sum (USER never negative),
  per-`reference` (per-movement) zero-sum, and system-wide `SUM(credits) == SUM(debits)` per currency. Each
  run persists a `reconciliation_runs` audit row; on violations it also logs an error. It returns the
  violations and **never auto-mutates**.
- A financial event always ends `COMPLETED`/`FAILED` or `DEAD` - never silently dropped. (Insufficient
  funds is a business success that emits `TransferFailed`, not a dead-letter.)
- **Reversal** (undo a completed transfer) is out of scope; it would be a **new** compensating transfer,
  never a mutation of the original.

## 10. Security

- **Auth:** DRF Token auth on every endpoint.
- **Authorization:** a caller may only transfer **from accounts they own** - enforced in the transfer
  **service** (`initiate_transfer` -> `AuthorizationError`/403), and may only read the balance/ledger of
  their own accounts and view a transfer they are party to (read views). Prevents IDOR; the sender is
  never trusted from the client.
- **Input validation:** DRF serializers at the boundary; `amount_minor > 0`; currency uppercased +
  allowlisted; same-currency only; `Idempotency-Key` required on `POST /transfers`.
- **Rate limiting:** `TransfersRateThrottle` (`UserRateThrottle` subclass, scope `transfers`, default
  60/min, env-tunable), Redis-backed, per authenticated user -> `429 rate_limited` with `Retry-After`.
- **Audit / data protection:** the immutable `ledger_entries` + append-only `outbox_events` are the
  system of record (what/when/why). Money in minor units; secrets/tokens and PII never logged. Append-only
  is enforced in prod by a restricted DB role (`ops/ledger-append-only.sql`).

## 11. MONEY RULES - never violate

1. **Never mutate a balance directly.** Money moves only by writing `ledger_entries`; balance is derived.
2. **`ledger_entries` is append-only.** Never UPDATE/DELETE a posted entry; corrections are new entries.
   Enforced by service discipline + a restricted prod DB role.
3. **Debit and credit are one atomic transaction.** Per `reference` (per movement), credits == debits.
4. **Lock accounts in ascending id order** - separate `select_for_update().get()` per id, never a single
   `ORDER BY ... FOR UPDATE`. Re-check balance/status inside the lock.
5. **Every state change emits an outbox event in the same txn.** Never publish to the bus directly.
6. **Idempotency:** client dedup in Redis (`SET NX`, 48h); worker exactly-once via `UNIQUE(reference,
   direction)`. `Idempotency-Key` is mandatory on `POST /transfers`.
7. **Money is integer minor units.** No floats, no Decimal arithmetic on balances.
8. **A financial event is never silently dropped** - it ends `COMPLETED`/`FAILED` or `DEAD` (alerted).
9. **Thin views, fat services.** Business logic (txns, locks, authz, events) lives in services, which
   raise domain exceptions, never HTTP. The worker calls the same services.
10. **All API responses use the standard envelope** via the central exception handler - never hand-formatted.

## 12. API surface

All under `/api/v1`, `Authorization: Token <token>` on every endpoint, all responses in the §13 envelope.

| Method | Path | Purpose | Auth | Returns |
|---|---|---|---|---|
| `POST` | `/accounts/` | create account (server-generated `account_id`) | user | `201` |
| `GET` | `/accounts/{id}/balance/` | current balance | owner | `200` |
| `GET` | `/accounts/{id}/ledger/` | ledger history (keyset-paginated) | owner | `200` |
| `POST` | `/transfers/` | initiate transfer (idempotent, async) | owner of sender | `202` (`200` replay) |
| `GET` | `/transfers/{id}/` | transfer status | party | `200` |

Plus `GET /api/v1/schema` (OpenAPI 3) and `/api/v1/docs` (Swagger UI). Transfer ids are UUIDv7.

Shapes:
- `POST /accounts` request `{ "currency" }` -> `{ "data": { "account_id": "acc_...", "currency", "account_type", "status" } }`.
- `POST /transfers` -> `{ "data": { "transfer_id": "<uuid>", "status": "PENDING" } }`; poll `GET /transfers/{id}`.
- `GET /accounts/{id}/ledger` -> `{ "data": { "items": [ { "direction", "amount_minor", "currency", "balance_after", "reference", "created_at" } ], "next_cursor": <id|null> } }` (`?cursor=` for the next page).

## 13. Conventions

**Service layer** (business logic, never in views/serializers): `accounts/services.py::create_account`;
`ledger/services.py::post_double_entry` (the atomic, locked posting); `transfers/services.py::
initiate_transfer` / `process_transfer` / `dead_letter_transfer`; `events/tasks.py::relay_outbox`;
`transfers/tasks.py::sweep_stuck_transfers`; `ledger/reconciliation.py::reconcile`. Views validate ->
call one service -> serialize.

**Envelope:** success `{"data": ...}`; failure `{"error": {"code","message","details?"}}` - via a single
central exception handler. Error codes -> HTTP:

| code | HTTP | raised by |
|---|---|---|
| `bad_request` | 400 | missing `Idempotency-Key`, malformed body |
| `validation_error` | 422 | DRF serializer/field validation (with `details`) |
| `rule_violation` | 422 | `RuleViolationError` - amount <= 0, owner<->type, currency mismatch, inactive account |
| `insufficient_funds` | 422 | `InsufficientFundsError` |
| `idempotency_key_conflict` | 409 | same key, different request body (`ConflictError`) |
| `forbidden` | 403 | caller doesn't own the sender / isn't a party (`AuthorizationError` / DRF `PermissionDenied`) |
| `unauthorized` | 401 | bad/missing token |
| `not_found` | 404 | unknown / inaccessible resource |
| `rate_limited` | 429 | throttling (`Retry-After` preserved) |
| `internal_error` | 500 | uncaught |

## 14. Testing

TDD on the money core. `pytest` + `pytest-django` + `factory_boy`. **Concurrency tests use a real DB**
(`transactional_db`) so `select_for_update` actually engages. Headline tests:
`test_concurrent_debits_cannot_double_spend` (N threads, funds for one -> exactly one COMPLETED),
`test_ledger_stays_consistent_under_concurrent_transfers` (randomized workload -> `reconcile()` clean +
money conserved), `test_concurrent_same_idempotency_key_creates_one_transfer` (same key -> one transfer),
`test_process_idempotent_on_redelivery` (redelivery -> posted once),
`test_sweeper_recovers_crashed_processing_transfer`,
`test_process_transfer_task_dead_letters_poison_message`. Coverage focus is the money-movement core, not
framework glue.

## 15. Dev workflow

`docker compose up` (db, redis, web, `worker-transfers`, `worker-default`, beat, flower);
`docker compose exec web pytest -q`; interactive tester at `/api/v1/docs` and the DEBUG-only
`/playground/`. Manual test walkthrough in [TESTING.md](TESTING.md).

**Observability (implemented):** a per-request correlation id (`X-Request-ID`, honored from the client)
injected into every structured log line; the worker binds it to the `transfer_id` so a transfer is
traceable across API and worker. Flower for live worker/queue health. Metrics (Prometheus/StatsD) and
Sentry are the planned next layer.

**Scaling strategy and the full decision log (with rejected alternatives) live in
[DESIGN.md](DESIGN.md) §6 and §8** - not duplicated here. When a decision changes, update DESIGN.md.
