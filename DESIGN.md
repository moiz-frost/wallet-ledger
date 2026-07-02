# Design Document - Event-Driven Wallet & Ledger Platform

A production-grade backend for a wallet & ledger system that processes transfers **asynchronously**
with strict financial correctness, idempotency, auditability, and failure recovery.

This document covers the architecture, data model and its rationale, the event flow, failure handling
and recovery, the scaling strategy, security & compliance, and the key decisions and trade-offs behind
the design. (`AGENTS.md` is the companion *implementation contract* - money rules, conventions, exact
schema - for engineers/agents building it.)

---

## 1. Overview

The system models money with a **double-entry ledger**: every movement is a balanced set of immutable
postings, and an account's balance is **derived** from those postings - never mutated in place. A
transfer is accepted synchronously (validated, persisted, returns a job id) and **processed
asynchronously** by a worker that performs the debit and credit atomically.

Reliability rests on three pillars:

1. **A double-entry ledger as the source of truth** - balances are provable, money is conserved.
2. **A transactional outbox** - events are written in the same txn as the state change (never lost);
   the ledger's `UNIQUE(reference, direction)` makes the worker's posting exactly-once. Durable audit trail.
3. **Atomic, lock-ordered posting** - debit and credit succeed or fail together; concurrent transfers
   on the same account are serialized to prevent double-spend.

Stack: **Python · Django + DRF · Celery · Redis · PostgreSQL**. It is a **single-domain modular
monolith** - simple to run and reason about, with clean module seams that could later be split into
services.

**Scope of this build:** the same-currency transfer pipeline (sync accept → async posting), the
double-entry ledger, idempotency, reconciliation, rate limiting, and observability are implemented.
Topup and reverse are *designed here* - they inform the schema and event model - but are **not built**
in this iteration.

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

Django apps (code modules in **one** schema - they may reference each other):

| Module | Responsibility |
|---|---|
| `accounts` | accounts + balance/account APIs |
| `ledger` | immutable `ledger_entries` + the atomic double-entry posting service |
| `transfers` | transfers + transfer API + the async worker + Redis idempotency |
| `events` | outbox model, the relay, sweeper, reconciliation, event envelope |
| `common` | auth, base classes, domain exceptions, the response envelope |

### Two paths

- **Synchronous request path:** authenticate → validate (serializer) → call one service → return the
  standard envelope. Money endpoints persist intent + an outbox event in one DB transaction.
- **Asynchronous processing path:** the relay turns committed outbox rows into Celery tasks; the worker
  consumes them idempotently and performs the money movement. **The worker and the API call the same
  service functions** - one body of business logic, two entry points.

### Layering

Business logic lives in **service functions**, never in views or serializers. Views are thin
(validate → call service → serialize); services own the transaction, locking, and event emission and
raise **domain exceptions** (mapped centrally to HTTP). This keeps the money logic framework-agnostic
and reusable by the worker.

---

## 3. Data Modelling

### Schema (5 tables, one schema)

- **`accounts`** - `id` (internal incremental PK, `BigAutoField`), public `account_id` (**DB-unique**,
  server-generated UUIDv7), `account_type` (`USER`/`SYSTEM`), `owner_id`, `currency`, `status`
  (`ACTIVE`/`FROZEN`/`CLOSED`).
- **`ledger_entries`** - *immutable, append-only* postings: `id` (`BigAutoField`), `transfer` (FK back to
  the causing transfer; null for funding/adjustments), `reference` (movement dedup key = the transfer's
  `public_id`, or a funding id), `kind`, `account_id`, `direction` (`DEBIT`/`CREDIT`), `amount_minor`,
  `balance_after`, `currency`, `created_at`. Append-only is enforced by service discipline (insert-only)
  and a restricted prod DB role (REVOKE UPDATE, DELETE), not by the (thin) model.
- **`transfers`** - the saga/job record: `id` (internal incremental PK, `BigAutoField`), `public_id`
  (UUIDv7 - the client-facing id, which also doubles as the ledger `reference`), sender/receiver FKs,
  `amount_minor`, `currency`, `status` (`PENDING`/`PROCESSING`/`COMPLETED`/`FAILED`), `failure_reason`,
  `attempts`, `kind`, timestamps. The ledger points back via the `transfer` FK above - there is no
  `ledger_transaction_id` column. **Idempotency keys live in Redis, not on the row.**
- **`outbox_events`** - `id`, `event_id`, `event_type`, `aggregate_type` + `aggregate_id` (what the event
  is about and its public id - the audit-trail link back to the transfer), `payload`, `status`
  (`PENDING → PUBLISHED`; `DEAD` after `OUTBOX_MAX_ATTEMPTS` failed publishes), `attempts`,
  `available_at` (backoff), timestamps. **Append-only - also the durable audit log.**
- **`reconciliation_runs`** - append-only audit trail of each reconciliation pass: `id`, `created_at`,
  `ok`, `violation_count`, `violations` (JSON). Written by the beat task and `manage.py reconcile` (not
  by `reconcile()` itself, which stays pure); it makes "the check ran at T and found X" durable and
  queryable (Django admin), not just a log line.

**DB constraints are deliberately minimal** (for write throughput, simpler dumps, and shard-friendliness).
The retained ones: `UNIQUE(account_id)` (public id), `UNIQUE(reference, direction)` on `ledger_entries`
(ledger-level idempotency - makes a posting exactly-once so a redelivered worker job can't double-post),
and `CHECK(amount_minor > 0)`. **Client idempotency is enforced in Redis** (`SET NX`, 48h TTL), not the
DB. **All FKs use `db_constraint=False`** - referential checks (e.g. an account's `owner_id`, a ledger
entry's `transfer`) are enforced at the app level, not by a DB foreign-key constraint, so the tables stay
**shard-friendly** (rows can live on different shards without a cross-shard FK). Models stay thin
(structure only). All other value/integrity rules are enforced in app code: row-local rules
(amount > 0, owner↔type) in pure validators (`apps/*/validators.py`) invoked by the service, and stateful
rules (no-overdraft for USER under the row lock, unique `account_id`) in the service. Currency match is a
synchronous pre-check in the request path before enqueue - the posting service assumes both accounts
already share a currency and does not re-check it. The reconciliation job verifies the money rules
continuously regardless. See §8.

### Why this schema

- **Double-entry, derived balance.** Every movement posts a balanced set of entries (`DEBIT sender` +
  `CREDIT receiver`); `balance = SUM(credits) − SUM(debits)`, surfaced as the latest entry's
  `balance_after`. Money is **provably conserved** (system-wide balances sum to zero) and any balance is
  reconstructable from the entry stream - the integrity guarantee a mutable balance column can't give.
- **`SYSTEM` accounts** (e.g. `external_clearing`) are the counterparties that keep money entering the
  system (topups) balanced, so *every* operation is genuine double-entry - including funding.
- **Integer minor units** (`amount_minor`, `balance_after`) - never floats; no rounding/precision bugs.
- **The transfer is separate from the ledger.** `transfers` is the *operation/saga* (status, retries);
  `ledger_entries` is the *accounting record*. (Reversal - a compensating transfer - is out of scope
  here; it would be a **new** transfer row that posts a compensating movement, never a mutation of the
  original.)
- **The outbox doubles as the audit log** - `event_type` + `payload` + `created_at`, append-only,
  reconstructing *what / when / why* without a second mechanism.

### Trade-offs (data model)

- **Derived balance** vs a cached balance column: append-only and drift-free with free point-in-time
  history, at the cost of a balance read being an indexed latest-entry lookup rather than an O(1) read.
- **Flat `ledger_entries`** (one table; a `transfer` FK + a shared `reference` link the two entries of a
  movement) vs a journal-header + line-items pair: simpler for our always-2-entry movements, at the cost
  of repeating movement metadata across entries.

---

## 4. Event Flow (transfer lifecycle)

Events are first-class - they drive async processing **and** form the audit trail. The brief's four
event names map directly onto the lifecycle.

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
  worker task is enqueued - there is **no** consumer-ack / `confirmed` status. Exactly-once *effect*
  comes from **ledger-level idempotency** (`UNIQUE(reference, direction)`): a redelivered job's insert is
  a no-op. (A future downstream-consumer inbox + consumer-ack lifecycle - `confirmed` status,
  re-publish-unconfirmed - is a natural next step, not built here.)
- **Status is owned by the transfer**; the worker sets it directly and emits `TransferCompleted`/
  `TransferFailed` in the **same transaction**, so state and event never diverge. `PROCESSING` is a
  status transition (observable on the transfer row), not a separate emitted event. The status API
  returns exactly the brief's four values.
- **Reversal / topup are out of scope** in this build (no endpoint, service, or schema). A reversal
  would be a **new** transfer that posts a compensating movement (entries swapped) - never a mutation of
  the original; topup would emit `TopupCompleted`. Both would reuse the same posting service.

---

## 5. Failure Handling & Recovery

The money movement is **one atomic local transaction**, so most failures need no compensation - they
roll back cleanly. Recovery is by *re-delivery* (safe because consumers are idempotent), not by undoing
half-done work.

| Scenario | Committed? | Resolution | Compensation? |
|---|---|---|---|
| Insufficient funds / frozen / unknown account | no (rollback) | worker emits `TransferFailed` → `FAILED` | No |
| **Worker crashes mid-processing** | no (rollback) | task re-delivered; reprocessed safely (ledger `UNIQUE(reference,direction)` dedups) | No |
| Stuck `PENDING` (crash before publish) | transfer row only | sweeper re-enqueues the transfer | No |
| Stuck `PROCESSING` (crash after claim) | no (rollback) | sweeper re-enqueues; ledger uniqueness prevents a double-post | No |
| Outbox event won't publish (repeated failure) | nothing financial | relay caps at `OUTBOX_MAX_ATTEMPTS` → `DEAD` → alert → manual replay | No |
| **Poison worker task** (repeated unexpected error) | no (rollback each try) | bounded retry (≤5, backoff) → terminal `FAILED(processing_error)` | No |
| Completed transfer must be undone (fraud/refund) | money moved | a compensating transfer *(out of scope)* | *(future)* |

**Recovery strategy:**

- **Sweeper** (`sweep_stuck_transfers`, Celery beat) operates on the **`transfers`** table: re-enqueues
  transfers stuck `PENDING`/`PROCESSING` past a threshold (worker-crash / lost-task backstop).
  Convergence is automatic because `process_transfer` is idempotent (ledger `UNIQUE(reference,
  direction)` means a re-driven job that already posted can't double-post). (A separate outbox
  dead-letter - next bullet - caps events the relay can't publish.)
- **Dead-letter (implemented):** the relay caps retries at `OUTBOX_MAX_ATTEMPTS` (default 10) → marks
  the event `DEAD`, logs an alert, and stops retrying; `manage.py replay_dead_events` (or the admin
  "replay" action) returns them to `PENDING`. Separately, the worker task retries an unexpected error up
  to 5× with backoff, then dead-letters the transfer to `FAILED(processing_error)` so a poison message
  can't loop forever. A financial event always ends `COMPLETED`/`FAILED` or `DEAD` - never silently
  dropped. (Insufficient funds is a *business success* that emits `TransferFailed`, not a dead-letter.)
- **Reconciliation** (Celery beat, distinct from the sweeper - it verifies *integrity*, not delivery):
  asserts every account `balance == SUM(credits) − SUM(debits)`, per-`reference` (per-movement) zero-sum, and
  **system-wide `SUM(credits) == SUM(debits)` per currency** (no money created/destroyed). Every run
  persists a **`reconciliation_runs`** row (ok / count / the violation list) as a durable, admin-queryable
  audit trail; on any mismatch it also **logs an error** (the hook for a metric/alert) and returns the
  violations. It **never auto-mutates** the ledger.

**Correctness guarantees:** no partial updates (atomic txn); no double-spend (lock + re-check at
posting); no lost or double-applied transfer (outbox + ledger `UNIQUE(reference,direction)`); no negative USER balance (in-lock service
check + reconciliation); deadlock-free under concurrent `A→B`/`B→A` - both rows are locked by separate
`select_for_update().get()` calls in Python `sorted(id)` order, so every poster acquires locks in the
same order (a single ordered `FOR UPDATE` query would not guarantee this in Postgres).

---

## 6. Scaling Strategy

- **Stateless API + workers scale horizontally.** The outbox decouples request throughput from
  processing throughput, so bursts queue instead of failing.
- **Worker autoscaling on queue depth** (e.g. KEDA on Celery/Redis queue length); money-movement runs
  on a dedicated, capacity-reserved queue so it can't be starved.
- **The DB is the write ceiling** (single primary, strong consistency). Mitigations, in escalation
  order: read replicas for balance/history reads; keep transactions short; split the hot SYSTEM
  clearing account into sub-accounts; partition the append-only tables by time/account and archive cold
  data; ultimately **shard by account** (the event-driven, no-cross-account-join design makes this
  feasible - cross-shard transfers become a saga).
- **Idempotency + outbox are what make horizontal scale safe** - more workers = more duplicate
  delivery, which the ledger `UNIQUE(reference, direction)` dedups; the outbox guarantees nothing is lost.
- **Trade-off:** we choose **strong consistency** (single primary + locks) over write throughput - the
  correct trade for money. Sharding/eventual-consistency is introduced only when scale demands it.

### Async delivery & operability (Celery + Redis)

- **Pipeline:** the **relay** (`relay_outbox`, a Celery-beat task every 5s) publishes `PENDING` outbox
  rows - enqueuing `process_transfer_task` on the dedicated **`transfers`** queue and marking rows
  `PUBLISHED`; the **worker** processes them; a **sweeper** (`sweep_stuck_transfers`, every 60s)
  re-enqueues transfers stuck `PENDING`/`PROCESSING` with nothing posted (worker-crash / lost-task
  backstop, idempotent to re-run). Both beat tasks run on the `default` queue (`worker-default`) so they
  never block the `transfers` hot-path (`worker-transfers`), which scales independently.
- **Delivery semantics:** `acks_late=True` gives **at-least-once** execution (crash mid-task →
  redelivery) - which is exactly why every task is idempotent. **Redis has no native ack/redelivery**;
  Celery, via **Kombu** (its transport layer), emulates it with an "unacked" sorted-set + a
  **`visibility_timeout`** (3600s): a message unacked past the timeout is restored to the queue. The
  timeout must exceed the longest task runtime, or a still-running task is redelivered.
- **No result backend** (`task_ignore_result`): the **DB is the source of truth**. A transfer's
  observable state is its row (`status`/`failure_reason`) + its ledger entries + the outbox audit
  log - not a Celery task result. Operational visibility comes from **structured logs with a correlation
  id** (`X-Request-ID`, bound to the `transfer_id` in the worker so one transfer is traceable across API
  and worker - *implemented*) and **Flower** for live worker/queue health (*running on `:5555`*); domain
  **metrics** (transfers-by-status, latency, queue depth) are *planned*. None need a result backend.
- **Downstream consumers (future):** if notifications/reporting are added, they'd dedup redelivered
  events with an inbox table (`(event_id, consumer)` PK). Not built here - the transfer worker's own
  idempotency is ledger-level (`UNIQUE(reference, direction)`), so no inbox is needed today.
- **Real-time updates (future UI):** clients currently **poll** `GET /transfers/{id}`. For a UI, add
  **Server-Sent Events (SSE)** - a stream endpoint pushing `PENDING→COMPLETED/FAILED` transitions as they
  occur (fed from the outbox events / a Redis pub-sub channel), so the client updates without polling.

---

## 7. Security & Compliance

**Security**
- **Auth:** token auth on every endpoint (the brief's "simple API key/token").
- **Authorization:** a caller may only transfer **from accounts they own** - enforced in the transfer
  **service** (`initiate_transfer` → `AuthorizationError`/403), not the view - and may only read the
  balance/ledger of their **own** accounts and view a transfer they are **party to** (read views).
  Prevents IDOR; the sender is never trusted from the client.
- **Input validation:** DRF serializers at the boundary reject unknown/invalid fields before any
  business logic; `amount_minor > 0`; same-currency only (`request == sender == receiver` currency);
  the `Idempotency-Key` header is required on `POST /transfers`. Validation failures return a
  consistent `422` envelope.
- **Rate limiting / abuse prevention:** DRF throttling (Redis-backed). Implemented as
  `TransfersRateThrottle` (a `UserRateThrottle` subclass, scope `transfers`, default 60/min,
  env-tunable) on `POST /transfers`, keyed on the authenticated user → `429 rate_limited` with a
  `Retry-After` header. (Key on the verified token/user, never an unverified client claim.)

**Idempotency strategy** - two boundaries, two mechanisms:
1. *Client → API:* the client `Idempotency-Key` (header) → **Redis** `SET NX` with a **48h TTL**. A
   duplicate with the same body **replays** the original transfer (`200`); a different body → `409`.
   Redis is the *sole* dedup store (no DB unique), so production must run it with **AOF persistence** -
   a key lost inside the window could otherwise double-create.
2. *Queue → worker:* `UNIQUE(reference, direction)` on `ledger_entries` - a redelivered job's insert
   raises `IntegrityError` → no-op, so posting is exactly-once (no transfer-row lock needed). The
   failure path (no ledger row) is deduped by a compare-and-set on the transfer status.

**Audit design** - the immutable `ledger_entries` (the financial record: what/when, debit/credit,
counterparty) plus the append-only `outbox_events` (the process record: every state-change event with
its payload and timestamp) together reconstruct **what happened, when, and why**, end to end. Manual
admin actions (topup/reverse, designed) would be captured as events with the acting principal - an `actor` field on the audit event is designed, not yet added.

**Data protection & compliance** - money in integer minor units; minimize PII in event payloads;
secrets/tokens never logged; the ledger/outbox are the system of record and are archived (never
deleted) per the partitioning plan; admin money operations are privileged and a real deployment adds a
maker-checker (second approver) above a threshold.

---

## 8. Key Decisions & Trade-offs

Every choice below was deliberate, with a rejected alternative. This section is the core of the
system's reasoning.

| Decision | Chosen | Over | Why / trade-off |
|---|---|---|---|
| **Deployment** | Single-domain modular monolith | 2-context microservice / separate services | Simplicity; **no distributed transaction** for the atomic debit+credit. Lose independent deploy/scale - the event bus is kept as the future extraction seam. |
| **Async queue** | Celery + Redis | RabbitMQ / DB-backed `SKIP LOCKED` | Ops simplicity; Redis is reused for cache/throttle. Redis's weaker delivery guarantees are **mitigated by DB-as-source-of-truth + reconciliation** - the broker is delivery, not truth. |
| **Event delivery** | Transactional outbox | Direct enqueue / Django signals | No lost or rolled-back events + a durable audit log. Cost: more moving parts (relay, sweeper). |
| **Balance** | Derived (`balance_after` on entries) | Mutable cached `account_balances` | Append-only, no drift, free point-in-time history. Cost: current balance is an indexed latest-entry lookup, not an O(1) column read. |
| **Ledger shape** | Flat `ledger_entries` | Journal header + line-item tables | Simpler - movements are always 2 entries in scope. Cost: movement metadata repeats across entries. |
| **Holds** | None - single-phase atomic posting | Hold/escrow (reserve → capture) | Simpler; correctness is guaranteed by the in-lock check at posting. Cost: a transfer can be accepted (`202`) then `FAILED` if funds vanish before processing. |
| **Idempotency** | Redis `SET NX`, 48h TTL; duplicate → **replay**, `409` on conflicting body | DB `UNIQUE` / idempotency table | Throughput + bounded memory (keys expire). Cost: Redis is the sole dedup store, so it needs **AOF** (a lost key could double-create) and adds an in-flight Redis dependency on the write path. |
| **Topup / reverse** | Out of scope (not built) | Building them now | Only the **core transfer** is required; kept the model to what's built (removed the reversal schema too). |
| **Concurrency** | Pessimistic `SELECT FOR UPDATE` - separate per-row `select_for_update().get()` in Python `sorted(id)` order (NOT a single `ORDER BY … FOR UPDATE` query) | Optimistic / advisory / distributed locks | Deadlock-safe because every poster locks in the same id order; a single ordered query would not guarantee this (Postgres takes row locks during the scan, before any sort). Cost: serializes a hot account - the single-primary write ceiling. |
| **No-overdraft** | In-lock service check for **USER** debits + reconciliation | DB `CHECK` | Enforced in the posting service under the row lock (concurrency-safe), then verified by reconciliation. USER accounts cannot go negative; **SYSTEM** (bookkeeping) accounts are deliberately allowed to, as the double-entry counterweight - see the DB-constraints row below. |
| **DB constraints** | Minimal - validate in the app (thin models; row-local rules in pure validators, stateful rules in the service); keep only integrity/dedup constraints | Full DB constraints (CHECK, FK, all uniques) | Write throughput, simpler dumps, shard-friendliness. Trade-off: referential integrity + no-overdraft rely on app code + reconciliation. Kept at the DB: `UNIQUE(account_id)`, ledger `UNIQUE(reference, direction)`, `CHECK(amount_minor > 0)` - the rules app code can't safely replace. |
| **Consistency** | Strong (single primary + locks) | Eventual / sharded up front | Correctness over throughput - the right trade for money; shard only when scale demands it. |

---

## Appendix - What I'd improve with more time

- A real observability stack (metrics dashboards + alerts on `ledger.discrepancy`, DLQ depth, transfer
  success rate) - designed, deferred in scope.
- Maker-checker approval flow for admin topup/reverse above a threshold.
- A generic idempotency-key store (cached responses) if more money endpoints are added.
- Withdrawals / external settlement (would reintroduce holds + external reconciliation).
