# PRD — Event-Driven Wallet & Ledger Platform

**Status:** Draft · **Type:** Backend platform · **Related:** [`DESIGN.md`](DESIGN.md) (technical
design), [`AGENTS.md`](AGENTS.md) (implementation contract)

> Authoring note: written to the PRD skill's structure (executive summary → personas/stories →
> architecture → measurable success criteria → acceptance criteria → phased rollout + risk). Per that
> skill, requirements are **quantified** — no "fast"/"robust" without a number or a testable condition.

---

## 1. Executive summary

A backend platform that lets accounts hold money and transfer it to one another **asynchronously**,
with **provable financial correctness**. Every movement is recorded in an immutable **double-entry
ledger**; balances are derived from it, never mutated in place. Transfers are accepted synchronously
(validated, persisted, given a job id) and settled by a background worker that performs the debit and
credit atomically.

The product exists because money movement must be **correct under concurrency and failure** — no
double-spend, no partial updates, no lost or duplicated transfers — and **fully auditable** (every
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
| **Ops / Admin** | Funds accounts, reverses transfers, investigates/recovers. |

- As an **API consumer**, I create an account and receive a unique `account_id`.
- As an **API consumer**, I initiate a transfer with an idempotency key and immediately get a
  `transfer_id` I can poll, so a network retry never double-charges.
- As an **account holder**, I read my current balance and my full debit/credit history with timestamps
  and references.
- As **Ops**, I top up an account so it can transact, and I reverse a completed transfer when required.
- As **Ops**, I rely on automatic recovery of stuck transfers and on a reconciliation job that proves
  the ledger is internally consistent.

---

## 5. Functional requirements

| # | Requirement |
|---|---|
| FR1 | Create an account with a unique `account_id`, currency, and owner. |
| FR2 | Initiate a transfer: idempotent (client `Idempotency-Key` header, required), returns `202` + `transfer_id`, never settles synchronously. |
| FR3 | A background worker performs the debit + credit as one atomic double-entry posting. |
| FR4 | Fetch transfer status: exactly `PENDING` / `PROCESSING` / `COMPLETED` / `FAILED`. |
| FR5 | Fetch an account balance that is always correct (derived from the ledger). |
| FR6 | Fetch ledger history: each entry exposes direction (debit/credit), amount, timestamp, transaction reference. |
| FR7 | (Admin) Top up a USER account from a SYSTEM clearing account (balanced double-entry). |
| FR8 | (Admin) Reverse a `COMPLETED` transfer as a **separate** reversal transaction; the original is immutable. |
| FR9 | Emit domain events (`TransferRequested/Processing/Completed/Failed`, `TopupCompleted`, `TransferReversed`) via a transactional outbox. |
| FR10 | Recover failures: re-deliver stuck events (sweeper), dead-letter the exhausted ones with an alert, and reconcile ledger integrity on a schedule. |

> **Build status.** FR1–FR6, FR9 (events emitted: `TransferRequested`/`Completed`/`Failed`), and FR10
> are **implemented**. **FR7 (topup) and FR8 (reverse)** — and the `TransferProcessing` /
> `TopupCompleted` / `TransferReversed` events — are **designed here (schema + model) but not built** in
> this iteration (see [DESIGN.md](DESIGN.md) §1 scope + the README Assumptions). `PROCESSING` is a
> status transition, not an emitted event.

---

## 6. Non-functional requirements (quantified)

| Area | Requirement |
|---|---|
| **Correctness / consistency** | The G1 invariants hold **continuously**; reconciliation runs on a schedule and reports 0 discrepancies. No partial updates (debit+credit are one transaction). |
| **Concurrency** | Given an account funded for exactly one transfer, **N** concurrent transfers yield **exactly 1** `COMPLETED` and `N−1` `FAILED`; **0** double-spends; deadlock-free under concurrent `A→B` / `B→A`. |
| **Delivery semantics** | At-least-once delivery + idempotent consumers ⇒ **exactly-once effect**; **0** financial events silently dropped (each ends `COMPLETED`/`FAILED` or `dead`+alert). |
| **Performance (targets)** | `POST /transfers` (sync path: validate + 2 inserts) **p99 < 200 ms**; balance/status reads **p99 < 100 ms**; worker settles a transfer **p99 < 1 s** under normal load. |
| **Security** | Token auth on all endpoints; ownership-checked transfers (no IDOR); rate limiting on money endpoints; integer minor units; no PII in logs. |
| **Auditability / retention** | `ledger_entries` and the event log are append-only and retained (archived, never deleted). |

---

## 7. Technical architecture (summary)

Single-domain **Django + DRF + Celery + Redis + PostgreSQL** modular monolith. A **double-entry ledger**
(immutable `ledger_entries`, derived balance) is the source of truth; a **transactional outbox + inbox**
gives reliable, idempotent async processing and a durable audit trail; money is posted in **one atomic,
lock-ordered transaction**. Full detail (components, schema, event flow, scaling, trade-offs) in
[`DESIGN.md`](DESIGN.md).

---

## 8. Acceptance criteria (testable)

| # | Given / When / Then | Verifying test |
|---|---|---|
| AC1 | Account funded for 1; N concurrent transfers → **exactly 1** `COMPLETED`, balance never `< 0` | `test_concurrent_debits_cannot_double_spend`, `test_ledger_stays_consistent_under_concurrent_transfers` |
| AC2 | Same `Idempotency-Key` sent concurrently → **1** transfer, all responses share its id | `test_concurrent_same_idempotency_key_creates_one_transfer` |
| AC3 | Worker crashes mid-processing → no partial/double posting; transfer recovers | `test_sweeper_recovers_crashed_processing_transfer`, `test_process_idempotent_on_redelivery` |
| AC4 | Random workload of concurrent transfers + failures → all G1 invariants hold | `test_ledger_stays_consistent_under_concurrent_transfers` |
| AC5 | Balance gone by processing time → `FAILED(insufficient_funds)`; balances unchanged | `test_process_marks_failed_when_funds_gone` |
| AC6 | Reverse a `COMPLETED` transfer → a **separate** `REVERSAL` transfer; original untouched | **designed, not built** (no reverse endpoint/test in this iteration) |
| AC7 | Transfer from an account the caller doesn't own → `403`; malformed body → `422` | `test_api_cannot_transfer_from_unowned_account`, `test_drf_validation_error_is_422_with_details` |
| AC8 | Status endpoint only ever returns the four brief states | enforced by the `Transfer.Status` enum (no dedicated test) |

Poison-message and dead-letter handling add: `test_process_transfer_task_dead_letters_poison_message`, `test_relay_dead_letters_after_max_attempts`, `test_replay_dead_events_resets_to_pending`.

---

## 9. Phased rollout & risk analysis

| Phase | Delivers | Primary risk → mitigation |
|---|---|---|
| 0 — Scaffold | Project, compose, CI, app skeletons | Env drift → docker-compose + pinned deps |
| 1 — Ledger core | Accounts, `ledger_entries`, atomic posting service | Incorrect locking → ascending-id `FOR UPDATE` + concurrency tests before any API |
| 2 — Transfer flow | Idempotent initiate (202), worker, outbox/inbox, events | Lost/duplicate processing → outbox + inbox proven by crash/redelivery tests |
| 3 — Recovery | Sweeper, dead-letter, reconciliation | Silent drift → reconciliation invariant job + alerting |
| 4 — Admin ops | Topup, reverse-as-separate-transaction | Double-fund / double-reverse → unique constraints + guards |
| 5 — Security | Auth, ownership, rate limiting | IDOR / abuse → ownership checks + throttling tests |
| 6 — Docs/obs | README, AI_USAGE; observability (deferred) | Unverifiable claims → tests + reconciliation are the evidence |

---

## 10. Risks & mitigations

- **Hot-account contention** (row locks serialize a busy account) → keep transactions short; split the
  SYSTEM clearing account; shard by account at scale (`DESIGN.md` §6).
- **Broker message loss** (Redis) → the DB is the source of truth; reconciliation + the sweeper recover.
- **Idempotency-key reuse for a different op** → documented: a duplicate key replays the original, so
  clients must use a fresh key per transfer.
- **Reversal clawback** (receiver already spent the funds) → documented business policy; reversals may
  push a balance negative.

---

## 11. Assumptions & dependencies

- Transfers are **same-currency** (no FX).
- Accounts are funded via the **admin topup** path (no external PSP in scope).
- Callers are trusted internal services authenticated by token; single-region deployment.
- Dependencies: PostgreSQL, Redis; Celery + django-celery-beat.

---

## 12. Open questions

- Maker-checker (second-approver) threshold for admin topup/reverse?
- External/bank reconciliation model once a real settlement rail is added?
- Observability backend (Prometheus vs hosted) for the deferred metrics stack?
