# Design Document - Event-Driven Wallet & Ledger Platform

A backend for a wallet and ledger system that processes transfers asynchronously with double-entry
correctness, idempotency, an audit trail, and failure recovery.

Covers the architecture, data model, event flow, failure handling and recovery, scaling, security, and
the key decisions. `AGENTS.md` holds the implementation contract: money rules, conventions, exact schema.

---

## 1. Overview

Money is modelled with a double-entry ledger. Every movement is a balanced set of immutable postings,
and an account's balance is derived from those postings rather than mutated in place. A transfer is
accepted synchronously (validated, persisted, returns a job id) and processed asynchronously by a worker
that performs the debit and credit atomically.

Reliability rests on three things:

1. The double-entry ledger is the source of truth, so balances are reconstructable and money is conserved.
2. A transactional outbox writes events in the same transaction as the state change, so they are never
   lost. The ledger's `UNIQUE(reference, direction)` makes the worker's posting exactly-once. The outbox
   is also the audit trail.
3. Posting is atomic and lock-ordered. Debit and credit succeed or fail together, and concurrent
   transfers on the same account are serialized to prevent double-spend.

Stack: Python, Django + DRF, Celery, Redis, PostgreSQL. It's a single-domain modular monolith: simple to
run, with module seams that could later be split into services.

Scope of this build: the same-currency transfer pipeline (sync accept then async posting), the
double-entry ledger, idempotency, reconciliation, rate limiting, and observability. Topup and reverse are
designed here (they inform the schema and event model) but not built in this iteration.

---

## 2. Architecture

### Component breakdown

```
                          ┌─────────────────────────────────────────────┐
   client ──HTTP──▶  API (DRF)  ──▶  service layer  ──▶  PostgreSQL      │
                     (thin views)     (business logic,     (accounts,    │
                          │            txns, locks)         ledger,       │
                          │                                 transfers,    │
                          │                                 outbox)       │
                          └───────────────────────┬─────────────────────┘
                                                   │ outbox row (same txn)
                                                   ▼
   Redis ◀── relay (beat) ── reads pending outbox ── enqueues ──▶ Celery worker
     ▲                                                               │ calls the SAME
     │                                                               ▼ service layer
     └──────────── sweeper + reconciliation (beat) ◀────────── post (ledger-idempotent)
```

Django apps (code modules in one schema; they may reference each other):

| Module | Responsibility |
|---|---|
| `accounts` | accounts + balance/account APIs |
| `ledger` | immutable `ledger_entries` + the atomic double-entry posting service |
| `transfers` | transfers + transfer API + the async worker + Redis idempotency |
| `events` | outbox model, the relay, sweeper, reconciliation, event envelope |
| `common` | auth, base classes, domain exceptions, the response envelope |

### Two paths

Synchronous request path: authenticate, validate (serializer), call one service, return the standard
envelope. Money endpoints persist intent plus an outbox event in one DB transaction.

Asynchronous processing path: the relay turns committed outbox rows into Celery tasks; the worker
consumes them idempotently and moves the money. The worker and the API call the same service functions:
one body of business logic, two entry points.

### Layering

Business logic lives in service functions, never in views or serializers. Views are thin (validate, call
service, serialize). Services own the transaction, locking, and event emission, and raise domain
exceptions that are mapped centrally to HTTP. This keeps the money logic framework-agnostic and reusable
by the worker.

---

## 3. Data Modelling

### Schema (5 tables, one schema)

- **`accounts`**, `id` (internal PK, `BigAutoField`), public `account_id` (DB-unique, server-generated
  UUIDv7), `account_type` (`USER`/`SYSTEM`), `owner_id`, `currency`, `status` (`ACTIVE`/`FROZEN`/`CLOSED`).
- **`ledger_entries`**, immutable, append-only postings: `id` (`BigAutoField`), `transfer` (FK to the
  causing transfer; null for funding/adjustments), `reference` (movement dedup key = the transfer's
  `public_id`, or a funding id), `kind`, `account_id`, `direction` (`DEBIT`/`CREDIT`), `amount_minor`,
  `balance_after`, `currency`, `created_at`. Append-only is enforced by service discipline (insert-only)
  and a restricted prod DB role (REVOKE UPDATE, DELETE), not by the model.
- **`transfers`**, the saga/job record: `id` (internal PK, `BigAutoField`), `public_id` (UUIDv7, the
  client-facing id, which also doubles as the ledger `reference`), sender/receiver FKs, `amount_minor`,
  `currency`, `status` (`PENDING`/`PROCESSING`/`COMPLETED`/`FAILED`), `failure_reason`, `attempts`,
  `kind`, timestamps. The ledger points back via the `transfer` FK; there is no `ledger_transaction_id`
  column. Idempotency keys live in Redis, not on the row.
- **`outbox_events`**, `id`, `event_id`, `event_type`, `aggregate_type` + `aggregate_id` (what the event
  is about and its public id, the audit link back to the transfer), `payload`, `status` (`PENDING →
  PUBLISHED`; `DEAD` after `OUTBOX_MAX_ATTEMPTS` failed publishes), `attempts`, `available_at` (backoff),
  timestamps. Append-only, and the durable audit log.
- **`reconciliation_runs`**, append-only record of each reconciliation pass: `id`, `created_at`, `ok`,
  `violation_count`, `violations` (JSON). Written by the beat task and `manage.py reconcile`, not by
  `reconcile()` itself (which stays pure), so "the check ran at T and found X" is durable and queryable in
  Django admin.

DB constraints are minimal, for write throughput, simpler dumps, and shard-friendliness. The ones kept:
`UNIQUE(account_id)` (public id), `UNIQUE(reference, direction)` on `ledger_entries` (ledger-level
idempotency, so a redelivered worker job can't double-post), and `CHECK(amount_minor > 0)`. Client
idempotency is enforced in Redis (`SET NX`, 48h TTL), not the DB. All FKs use `db_constraint=False`;
referential checks (an account's `owner_id`, a ledger entry's `transfer`) run at the app level so rows can
live on different shards without a cross-shard FK. Models stay thin (structure only). Other rules run in
app code: row-local rules (amount > 0, owner↔type) in pure validators (`apps/*/validators.py`) called by
the service, and stateful rules (no-overdraft for USER under the row lock, unique `account_id`) in the
service. Currency match is a synchronous pre-check in the request path before enqueue; the posting service
assumes both accounts share a currency and does not re-check. Reconciliation verifies the money rules
continuously regardless. See §8.

### Why this schema

- **Double-entry, derived balance.** Every movement posts a balanced set of entries (`DEBIT sender` +
  `CREDIT receiver`); `balance = SUM(credits) − SUM(debits)`, surfaced as the latest entry's
  `balance_after`. System-wide balances sum to zero, and any balance is reconstructable from the entry
  stream, which a mutable balance column can't give you.
- **`SYSTEM` accounts** (e.g. `external_clearing`) are the counterparties that keep money entering the
  system (topups) balanced, so every operation is genuine double-entry, including funding.
- **Integer minor units** (`amount_minor`, `balance_after`), never floats, to avoid rounding bugs.
- **Transfer is separate from the ledger.** `transfers` is the operation/saga (status, retries);
  `ledger_entries` is the accounting record. Reversal is out of scope; it would be a new transfer row that
  posts a compensating movement, never a mutation of the original.
- **The outbox doubles as the audit log** (`event_type` + `payload` + `created_at`, append-only),
  reconstructing what/when/why without a second mechanism.

### Trade-offs

Derived balance over a cached balance column: append-only and drift-free with free point-in-time history,
at the cost of a balance read being an indexed latest-entry lookup rather than an O(1) column read.

Flat `ledger_entries` (one table; a `transfer` FK plus a shared `reference` link the two entries of a
movement) over a journal-header + line-items pair: simpler for our always-2-entry movements, at the cost
of repeating movement metadata across entries.

---

## 4. Event Flow (transfer lifecycle)

Events drive async processing and form the audit trail. The brief's four event names map onto the
lifecycle.

```
POST /transfers
  └─ ONE txn: transfers(PENDING) + outbox(TransferRequested)        → 202 {transfer_id, status:PENDING}
relay (beat)
  └─ publish TransferRequested → enqueue Celery task → outbox 'published'
worker (consumes TransferRequested) - process_transfer()
  ├─ claim PENDING→PROCESSING (its own committed step; a status transition, not an event)
  └─ ONE txn: lock sender+receiver (ascending id), re-check balance,
              write DEBIT + CREDIT (exactly-once via UNIQUE(reference,direction)),
              status COMPLETED, emit TransferCompleted
                                                 (fail path → FAILED, emit TransferFailed)
sweeper (beat)
  └─ re-enqueue transfers stuck PENDING/PROCESSING with nothing posted (recovery);
     relay caps un-publishable outbox events → DEAD
```

```
              claim (lock)             post ok
 PENDING ───────────────────▶ PROCESSING ──────────────▶ COMPLETED
                                   └────────── post fails ──────────▶ FAILED
```

- **Fire-and-forget relay (as built):** the relay marks the `TransferRequested` row `PUBLISHED` once the
  worker task is enqueued. There is no consumer-ack or `confirmed` status. The exactly-once effect comes
  from ledger-level idempotency (`UNIQUE(reference, direction)`): a redelivered job's insert is a no-op. A
  downstream-consumer inbox with a `confirmed` status and re-publish-unconfirmed is a natural next step,
  not built here.
- **Status is owned by the transfer.** The worker sets it directly and emits `TransferCompleted`/
  `TransferFailed` in the same transaction, so state and event never diverge. `PROCESSING` is a status
  transition on the transfer row, not a separate event. The status API returns exactly the brief's four
  values.
- **Reversal and topup are out of scope** (no endpoint, service, or schema). A reversal would be a new
  transfer that posts a compensating movement (entries swapped), never a mutation of the original; topup
  would emit `TopupCompleted`. Both would reuse the same posting service.

---

## 5. Failure Handling & Recovery

The money movement is one atomic local transaction, so most failures roll back cleanly and need no
compensation. Recovery is by re-delivery, which is safe because consumers are idempotent.

| Scenario | Committed? | Resolution | Compensation? |
|---|---|---|---|
| Insufficient funds / frozen / unknown account | no (rollback) | worker emits `TransferFailed` → `FAILED` | No |
| Worker crashes mid-processing | no (rollback) | task re-delivered; reprocessed safely (ledger `UNIQUE(reference,direction)` dedups) | No |
| Stuck `PENDING` (crash before publish) | transfer row only | sweeper re-enqueues the transfer | No |
| Stuck `PROCESSING` (crash after claim) | no (rollback) | sweeper re-enqueues; ledger uniqueness prevents a double-post | No |
| Outbox event won't publish (repeated failure) | nothing financial | relay caps at `OUTBOX_MAX_ATTEMPTS` → `DEAD` → alert → manual replay | No |
| Poison worker task (repeated unexpected error) | no (rollback each try) | bounded retry (≤5, backoff) → terminal `FAILED(processing_error)` | No |
| Completed transfer must be undone (fraud/refund) | money moved | a compensating transfer (out of scope) | future |

**Recovery:**

- **Sweeper** (`sweep_stuck_transfers`, Celery beat) operates on `transfers`: re-enqueues transfers stuck
  `PENDING`/`PROCESSING` past a threshold (worker-crash / lost-task backstop). Convergence is automatic
  because `process_transfer` is idempotent (a re-driven job that already posted can't double-post).
- **Dead-letter:** the relay caps retries at `OUTBOX_MAX_ATTEMPTS` (default 10), marks the event `DEAD`,
  logs an alert, and stops retrying; `manage.py replay_dead_events` or the admin "replay" action returns
  them to `PENDING`. Separately, the worker task retries an unexpected error up to 5× with backoff, then
  dead-letters the transfer to `FAILED(processing_error)` so a poison message can't loop forever. A
  financial event always ends `COMPLETED`/`FAILED` or `DEAD`, never silently dropped. (Insufficient funds
  is a business success that emits `TransferFailed`, not a dead-letter.)
- **Reconciliation** (Celery beat, distinct from the sweeper; it verifies integrity, not delivery):
  asserts every account `balance == SUM(credits) − SUM(debits)`, per-`reference` zero-sum, and system-wide
  `SUM(credits) == SUM(debits)` per currency. Every run persists a `reconciliation_runs` row (ok / count /
  violation list) as a durable, admin-queryable trail; on any mismatch it logs an error (the hook for a
  metric/alert) and returns the violations. It never auto-mutates the ledger.

**Correctness guarantees:** no partial updates (atomic txn); no double-spend (lock plus re-check at
posting); no lost or double-applied transfer (outbox plus ledger `UNIQUE(reference,direction)`); no
negative USER balance (in-lock service check plus reconciliation); deadlock-free under concurrent
`A→B`/`B→A`. Both rows are locked by separate `select_for_update().get()` calls in Python `sorted(id)`
order, so every poster acquires locks in the same order. A single ordered `FOR UPDATE` query would not
guarantee this in Postgres.

---

## 6. Scaling Strategy

- **Stateless API and workers scale horizontally.** The outbox decouples request throughput from
  processing throughput, so bursts queue instead of failing.
- **Worker autoscaling on queue depth** (e.g. KEDA on Celery/Redis queue length). Money-movement runs on
  a dedicated, capacity-reserved queue so it can't be starved.
- **The DB is the write ceiling** (single primary, strong consistency). Mitigations, in escalation order:
  read replicas for balance/history reads; keep transactions short; split the hot SYSTEM clearing account
  into sub-accounts; partition the append-only tables by time/account and archive cold data; ultimately
  shard by account. The no-cross-account-join design makes sharding feasible; cross-shard transfers become
  a saga.
- **Idempotency plus outbox make horizontal scale safe.** More workers means more duplicate delivery,
  which the ledger `UNIQUE(reference, direction)` dedups; the outbox guarantees nothing is lost.
- **Trade-off:** strong consistency (single primary + locks) over write throughput, the right trade for
  money. Sharding and eventual consistency come in only when scale demands it.

### Async delivery & operability (Celery + Redis)

- **Pipeline:** the relay (`relay_outbox`, a Celery-beat task every 5s) publishes `PENDING` outbox rows,
  enqueuing `process_transfer_task` on the dedicated `transfers` queue and marking rows `PUBLISHED`; the
  worker processes them; a sweeper (`sweep_stuck_transfers`, every 60s) re-enqueues transfers stuck
  `PENDING`/`PROCESSING` with nothing posted (idempotent to re-run). Both beat tasks run on the `default`
  queue (`worker-default`) so they never block the `transfers` hot-path (`worker-transfers`), which scales
  independently.
- **Delivery semantics:** `acks_late=True` gives at-least-once execution (crash mid-task means
  redelivery), which is why every task is idempotent. Redis has no native ack/redelivery; Celery, via
  Kombu, emulates it with an "unacked" sorted-set plus a `visibility_timeout` (3600s): a message unacked
  past the timeout is restored to the queue. The timeout must exceed the longest task runtime, or a
  still-running task is redelivered.
- **No result backend** (`task_ignore_result`): the DB is the source of truth. A transfer's observable
  state is its row (`status`/`failure_reason`) plus its ledger entries plus the outbox log, not a Celery
  task result. Operational visibility comes from structured logs with a correlation id (`X-Request-ID`,
  bound to the `transfer_id` in the worker so one transfer is traceable across API and worker;
  implemented) and Flower for live worker/queue health (running on `:5555`). Domain metrics
  (transfers-by-status, latency, queue depth) are planned. None need a result backend.
- **Downstream consumers (future):** notifications/reporting would dedup redelivered events with an inbox
  table (`(event_id, consumer)` PK). Not built here; the transfer worker's own idempotency is ledger-level
  (`UNIQUE(reference, direction)`), so no inbox is needed today.
- **Real-time updates (future UI):** clients currently poll `GET /transfers/{id}`. For a UI, add
  Server-Sent Events: a stream endpoint pushing `PENDING→COMPLETED/FAILED` transitions as they occur (fed
  from the outbox events / a Redis pub-sub channel), so the client updates without polling.

---

## 7. Security & Compliance

**Security**

- **Auth:** token auth on every endpoint (the brief's "simple API key/token").
- **Authorization:** a caller may only transfer from accounts they own, enforced in the transfer service
  (`initiate_transfer` → `AuthorizationError`/403), not the view; and may only read the balance/ledger of
  their own accounts and view a transfer they are party to (read views). This prevents IDOR; the sender is
  never trusted from the client.
- **Input validation:** DRF serializers at the boundary reject unknown/invalid fields before any business
  logic; `amount_minor > 0`; same-currency only (`request == sender == receiver` currency); the
  `Idempotency-Key` header is required on `POST /transfers`. Validation failures return a `422` envelope.
- **Rate limiting:** DRF throttling (Redis-backed), implemented as `TransfersRateThrottle` (a
  `UserRateThrottle` subclass, scope `transfers`, default 60/min, env-tunable) on `POST /transfers`, keyed
  on the authenticated user → `429 rate_limited` with a `Retry-After` header. Keyed on the verified
  token/user, never an unverified client claim.

**Idempotency**, two boundaries, two mechanisms:

1. Client → API: the client `Idempotency-Key` header → Redis `SET NX` with a 48h TTL. A duplicate with the
   same body replays the original transfer (`200`); a different body → `409`. Redis is the sole dedup store
   (no DB unique), so production must run it with AOF persistence, since a key lost inside the window could
   double-create.
2. Queue → worker: `UNIQUE(reference, direction)` on `ledger_entries`. A redelivered job's insert raises
   `IntegrityError` and is a no-op, so posting is exactly-once (no transfer-row lock needed). The failure
   path (no ledger row) is deduped by a compare-and-set on the transfer status.

**Audit design**, the immutable `ledger_entries` (what/when, debit/credit, counterparty) plus the
append-only `outbox_events` (every state-change event with its payload and timestamp) together
reconstruct what happened, when, and why, end to end. Manual admin actions (topup/reverse, designed) would
be captured as events with the acting principal; an `actor` field on the audit event is designed, not yet
added.

**Data protection & compliance**, money in integer minor units; minimize PII in event payloads;
secrets/tokens never logged; the ledger/outbox are the system of record and are archived (never deleted)
per the partitioning plan; admin money operations are privileged, and a real deployment adds a
maker-checker (second approver) above a threshold.

---

## 8. Key Decisions & Trade-offs

Each choice below has a rejected alternative and a one-line reason.

| Decision | Chosen | Over | Why / trade-off |
|---|---|---|---|
| Deployment | Single-domain modular monolith | 2-context microservice / separate services | Simplicity; no distributed transaction for the atomic debit+credit. Loses independent deploy/scale; the event bus is the future extraction seam. |
| Async queue | Celery + Redis | RabbitMQ / DB-backed `SKIP LOCKED` | Ops simplicity; Redis is reused for cache/throttle. Redis's weaker delivery guarantees are mitigated by DB-as-source-of-truth + reconciliation. |
| Event delivery | Transactional outbox | Direct enqueue / Django signals | No lost or rolled-back events, plus a durable audit log. Cost: more moving parts (relay, sweeper). |
| Balance | Derived (`balance_after` on entries) | Mutable cached `account_balances` | Append-only, no drift, free point-in-time history. Cost: current balance is an indexed latest-entry lookup, not an O(1) column read. |
| Ledger shape | Flat `ledger_entries` | Journal header + line-item tables | Simpler; movements are always 2 entries in scope. Cost: movement metadata repeats across entries. |
| Holds | None (single-phase atomic posting) | Hold/escrow (reserve then capture) | Simpler; correctness comes from the in-lock check at posting. Cost: a transfer can be accepted (`202`) then `FAILED` if funds vanish before processing. |
| Idempotency | Redis `SET NX`, 48h TTL; duplicate → replay, `409` on conflicting body | DB `UNIQUE` / idempotency table | Throughput + bounded memory (keys expire). Cost: Redis is the sole dedup store, so it needs AOF, and adds an in-flight Redis dependency on the write path. |
| Topup / reverse | Out of scope | Building them now | Only the core transfer is required; kept the model to what's built. |
| Concurrency | Pessimistic `SELECT FOR UPDATE`, separate per-row `select_for_update().get()` in Python `sorted(id)` order (not a single `ORDER BY … FOR UPDATE` query) | Optimistic / advisory / distributed locks | Deadlock-safe because every poster locks in the same id order; a single ordered query wouldn't guarantee this (Postgres takes row locks during the scan, before any sort). Cost: serializes a hot account. |
| No-overdraft | In-lock service check for USER debits + reconciliation | DB `CHECK` | Enforced in the posting service under the row lock (concurrency-safe), then verified by reconciliation. USER accounts can't go negative; SYSTEM accounts are deliberately allowed to, as the double-entry counterweight. |
| DB constraints | Minimal; validate in the app (thin models; row-local rules in pure validators, stateful rules in the service); keep only integrity/dedup constraints | Full DB constraints (CHECK, FK, all uniques) | Write throughput, simpler dumps, shard-friendliness. Trade-off: referential integrity + no-overdraft rely on app code + reconciliation. Kept at the DB: `UNIQUE(account_id)`, ledger `UNIQUE(reference, direction)`, `CHECK(amount_minor > 0)`. |
| Consistency | Strong (single primary + locks) | Eventual / sharded up front | Correctness over throughput; shard only when scale demands it. |

---

## Appendix - What I'd improve with more time

- A real observability stack (metrics dashboards + alerts on `ledger.discrepancy`, DLQ depth, transfer
  success rate).
- Maker-checker approval flow for admin topup/reverse above a threshold.
- A generic idempotency-key store (cached responses) if more money endpoints are added.
- Withdrawals / external settlement (would reintroduce holds + external reconciliation).
