# PRD - Event-Driven Wallet & Ledger Platform

**Type:** Backend platform · **Related:** [`DESIGN.md`](DESIGN.md) (technical design),
[`AGENTS.md`](AGENTS.md) (implementation contract). Requirements are quantified where it matters.

---

## 1. Executive summary

A backend platform that lets accounts hold money and transfer it to one another **asynchronously**,
with **provable financial correctness**. Every movement is recorded in an immutable **double-entry
ledger**; balances are derived from it, never mutated in place. Transfers are accepted synchronously
(validated, persisted, given a job id) and settled by a background worker that performs the debit and
credit atomically.

The product exists because money movement must be **correct under concurrency and failure** - no
double-spend, no partial updates, no lost or duplicated transfers - and **fully auditable** (every
change reconstructable: what, when, why). Those two properties, not feature breadth, are the bar.

---

## 2. Goals & success criteria (measurable)

| # | Goal | Success criterion (measurable) |
|---|---|---|
| G1 | Financial correctness | Reconciliation reports **0 discrepancies**: for every account `balance == SUM(credits) − SUM(debits)`, every transaction is zero-sum, and **system-wide `SUM(all balances) == 0`**. No USER balance is ever `< 0`. |
| G2 | Idempotency | A duplicate request (same `Idempotency-Key`) creates **exactly 0** additional transfers; **100%** of such retries return the original `transfer_id`. |
| G3 | Async processing | **100%** of `POST /transfers` calls return a transfer id **without** moving money synchronously; settlement is performed by the worker. |
| G4 | Failure recovery | **0** lost or double-applied transfers across worker crash / message redelivery; a stuck transfer auto-recovers within **(visibility TTL + sweep interval)**. |
| G5 | Auditability | **100%** of money movements are reconstructable from `ledger_entries` + the event log (`what/when/why`). |
| G6 | Security | **100%** of endpoints require auth; a caller can transfer **only** from accounts they own; malformed input is rejected before any business logic. |

---

## 3. Non-goals (out of scope)

Withdrawals / external settlement, fees, multi-currency / FX, notifications, real bank/PSP integration,
holds / auth-capture, a full observability stack (designed, deferred), and any UI. These are documented
in `DESIGN.md` as extension points, not built.

---

## 4. Users & user stories

| Persona | Description |
|---|---|
| **API consumer** | The product/app integrating the wallet over REST. |
| **Account holder** | The end user whose money is held and moved. |
| **Ops / Admin** | Funds accounts, investigates/recovers. |

- As an **API consumer**, I create an account and receive a server-generated `account_id`.
- As an **API consumer**, I initiate a transfer with an idempotency key and immediately get a
  `transfer_id` I can poll, so a network retry never double-charges.
- As an **account holder**, I read my current balance and my full debit/credit history with timestamps
  and references.
- As **Ops**, I rely on automatic recovery of stuck transfers and on a reconciliation job that proves
  the ledger is internally consistent.

---

## 5. Functional requirements

| # | Requirement |
|---|---|
| FR1 | Create an account with a server-generated unique `account_id`, currency, and owner. |
| FR2 | Initiate a transfer: idempotent (client `Idempotency-Key` header, required), returns `202` + `transfer_id`, never settles synchronously. |
| FR3 | A background worker performs the debit + credit as one atomic double-entry posting. |
| FR4 | Fetch transfer status: exactly `PENDING` / `PROCESSING` / `COMPLETED` / `FAILED`. |
| FR5 | Fetch an account balance that is always correct (derived from the ledger). |
| FR6 | Fetch ledger history: each entry exposes direction (debit/credit), amount, timestamp, transaction reference. |
| FR7 | Emit domain events (`TransferRequested`/`Completed`/`Failed`) via a transactional outbox. |
| FR8 | Recover failures: re-enqueue stuck transfers (sweeper), dead-letter the exhausted ones with an alert, and reconcile ledger integrity on a schedule. |

> **Out of scope (not built):** admin topup and reverse. Funding for a demo goes through a SYSTEM
> clearing account directly (see TESTING.md). Reversal would be a separate compensating transfer.
> `PROCESSING` is a status transition, not an emitted event.

---

## 6. Non-functional requirements (quantified)

| Area | Requirement |
|---|---|
| **Correctness / consistency** | The G1 money rules hold **continuously**; reconciliation runs on a schedule and reports 0 discrepancies. No partial updates (debit+credit are one transaction). |
| **Concurrency** | Given an account funded for exactly one transfer, **N** concurrent transfers yield **exactly 1** `COMPLETED` and `N−1` `FAILED`; **0** double-spends; deadlock-free under concurrent `A→B` / `B→A`. |
| **Delivery semantics** | At-least-once delivery + idempotent consumers ⇒ **exactly-once effect**; **0** financial events silently dropped (each ends `COMPLETED`/`FAILED` or `dead`+alert). |
| **Performance (targets)** | `POST /transfers` (sync path: validate + 2 inserts) **p99 < 200 ms**; balance/status reads **p99 < 100 ms**; worker settles a transfer **p99 < 1 s** under normal load. |
| **Security** | Token auth on all endpoints; ownership-checked transfers (no IDOR); rate limiting on money endpoints; integer minor units; no PII in logs. |
| **Auditability / retention** | `ledger_entries` and the event log are append-only and retained (archived, never deleted). |

---

## 7. Technical architecture (summary)

Single-domain **Django + DRF + Celery + Redis + PostgreSQL** modular monolith. A **double-entry ledger**
(immutable `ledger_entries`, derived balance) is the source of truth; a **transactional outbox** gives
reliable async processing and a durable audit trail; client idempotency is **Redis-backed** (48h TTL)
and the worker's exactly-once posting is a ledger `UNIQUE(reference, direction)`; money is posted in
**one atomic, lock-ordered transaction**. Full detail (components, schema, event flow, scaling,
trade-offs) in [`DESIGN.md`](DESIGN.md).

---

## 8. Acceptance criteria (testable)

| # | Given / When / Then | Verifying test |
|---|---|---|
| AC1 | Account funded for 1; N concurrent transfers → **exactly 1** `COMPLETED`, balance never `< 0` | `test_concurrent_debits_cannot_double_spend`, `test_ledger_stays_consistent_under_concurrent_transfers` |
| AC2 | Same `Idempotency-Key` sent concurrently → **1** transfer, all responses share its id | `test_concurrent_same_idempotency_key_creates_one_transfer` |
| AC3 | Worker crashes mid-processing → no partial/double posting; transfer recovers | `test_sweeper_recovers_crashed_processing_transfer`, `test_process_idempotent_on_redelivery` |
| AC4 | Random workload of concurrent transfers + failures → all G1 money rules hold | `test_ledger_stays_consistent_under_concurrent_transfers` |
| AC5 | Balance gone by processing time → `FAILED(insufficient_funds)`; balances unchanged | `test_process_marks_failed_when_funds_gone` |
| AC6 | Same key + different body → `409`; own account only → `403`; malformed body → `422` | `test_api_idempotency_key_conflict_on_different_body`, `test_api_cannot_transfer_from_unowned_account`, `test_drf_validation_error_is_422_with_details` |
| AC7 | Status endpoint only ever returns the four brief states | enforced by the `Transfer.Status` enum (no dedicated test) |

Poison-message and dead-letter handling add: `test_process_transfer_task_dead_letters_poison_message`, `test_relay_dead_letters_after_max_attempts`, `test_replay_dead_events_resets_to_pending`.

---

## 9. Phased rollout & risk analysis

| Phase | Delivers | Primary risk → mitigation |
|---|---|---|
| 0 - Scaffold | Project, compose, CI, app skeletons | Env drift → docker-compose + pinned deps |
| 1 - Ledger core | Accounts, `ledger_entries`, atomic posting service | Incorrect locking → ascending-id `FOR UPDATE` + concurrency tests before any API |
| 2 - Transfer flow | Idempotent initiate (202), worker, outbox, events | Lost/duplicate processing → outbox + ledger `UNIQUE(reference,direction)` proven by crash/redelivery tests |
| 3 - Recovery | Sweeper, dead-letter, reconciliation | Silent drift → reconciliation rule-check job + alerting |
| 4 - Security | Auth, ownership (in the service), rate limiting | IDOR / abuse → ownership checks + throttling tests |
| 6 - Docs/obs | README, AI_USAGE; observability (deferred) | Unverifiable claims → tests + reconciliation are the evidence |

---

## 10. Risks & mitigations

- **Hot-account contention** (row locks serialize a busy account) → keep transactions short; split the
  SYSTEM clearing account; shard by account at scale (`DESIGN.md` §6).
- **Broker / idempotency-store loss** (Redis) → the DB is the source of truth for money (reconciliation
  + sweeper recover delivery); since Redis now also holds idempotency keys, run it with **AOF
  persistence** so a lost key can't double-create inside the 48h window.
- **Idempotency-key reuse with a different body** → `409 idempotency_key_conflict`; same body replays
  the original (Redis, 48h TTL).

---

## 11. Assumptions & dependencies

- Transfers are **same-currency** (no FX).
- Accounts are funded from a **SYSTEM clearing account** directly (no admin topup endpoint / external PSP in scope).
- Callers are trusted internal services authenticated by token; single-region deployment.
- Dependencies: PostgreSQL, Redis (**AOF** in prod - it holds idempotency keys); Celery + its beat scheduler (static `CELERY_BEAT_SCHEDULE`).

---

## 12. Open questions

- Maker-checker (second-approver) threshold for admin topup/reverse?
- External/bank reconciliation model once a real settlement rail is added?
- Observability backend (Prometheus vs hosted) for the deferred metrics stack?
