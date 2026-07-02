# Transfer flows - every path through the system

How a transfer moves from a client `POST` to a terminal state, and every branch it can take:
accept-time rejects, async processing, failures, and the recovery backstops. This is the
"how it actually works" companion to the reasoning in AGENTS.md §5-§11 and DESIGN.md §5-§8.

## Cast

| Component | Where | Role |
|---|---|---|
| API (web) | `apps/transfers/views.py::create_transfer` → `services.initiate_transfer` | Synchronous accept: validate, claim idempotency, write the transfer + outbox event |
| Redis (cache) | `apps/common/idempotency.py` | Client-idempotency store (`SET NX`, 48h TTL) |
| Redis (broker) | Celery/Kombu | Task queue; at-least-once delivery |
| Relay | `apps/events/tasks.py::relay_outbox` (beat, 5s) | Publish PENDING outbox events → enqueue the worker |
| Worker | `apps/transfers/tasks.py::process_transfer_task` → `services.process_transfer` | Post the double-entry, finalise the transfer |
| Ledger | `apps/ledger/services.py::post_double_entry` | The only writer of `ledger_entries` |
| Sweeper | `apps/transfers/tasks.py::sweep_stuck_transfers` (beat, 60s) | Re-drive transfers stuck mid-flight |
| Reconciliation | `apps/ledger/tasks.py::reconcile_task` (beat, 300s) | Verify the money rules; never mutates |

**State machines**

- `Transfer.status`: `PENDING → PROCESSING → COMPLETED` (success) or `→ FAILED` (business or terminal error).
- `OutboxEvent.status`: `PENDING → PUBLISHED` (delivered) or `PENDING → DEAD` (relay gave up; replayable).

## Happy path

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API (web)
    participant DB as Postgres
    participant Rc as Redis (cache)
    participant Rb as Redis (broker)
    participant WD as worker-default (relay)
    participant WT as worker-transfers

    C->>A: 1. POST /transfers (+ Idempotency-Key)
    A->>Rc: 2. claim key (SET NX) - first request wins
    A->>DB: 3. one txn - Transfer(PENDING) + Outbox(TransferRequested, PENDING)
    A->>Rc: 4. record key → transfer (48h)
    A-->>C: 5. 202 · PENDING
    Note over C,WT: async - decoupled from the request
    WD->>DB: 6. relay (5s) - read PENDING outbox
    WD->>Rb: 7. enqueue process_transfer_task
    WD->>DB: 8. outbox → PUBLISHED
    Rb->>WT: 9. deliver task
    WT->>DB: 10. claim PENDING → PROCESSING (compare-and-set)
    WT->>DB: 11. txn - lock accounts, post DEBIT+CREDIT, → COMPLETED + Outbox(TransferCompleted)
    WT->>Rb: 12. ack (acks_late)
    C->>A: 13. GET /transfers/{id} → COMPLETED
```

The rest of this document is every branch off this path.

---

## A. Accept time (synchronous, inside the API request)

`create_transfer` runs guards in this order, then calls `initiate_transfer`. Everything here is
synchronous - the client gets the outcome in the response.

**API-layer guards** (DRF permissions + throttle + serializer, before the service):
1. **Missing `Idempotency-Key`** → `400 bad_request` (the `HasIdempotencyKey` permission raises `ParseError`).
2. **Malformed body / unknown or bad currency** → `422 validation_error` (`TransferCreateSerializer`; currency is uppercased and allow-listed).
3. **Unknown `sender`/`receiver` account** → `404 not_found` (`account_or_404`).
4. **Not authenticated** → `401 unauthorized`; **rate limited** → `429 rate_limited` (`TransfersRateThrottle` - 15/min per user in the dev compose via `TRANSFERS_THROTTLE_RATE`; `60/min` default).

**Service guards** (`initiate_transfer`), in exact order:
1. `check_amount_positive` → `422 rule_violation` if amount ≤ 0 or non-integer.
2. `check_distinct_accounts` → `422 rule_violation` if sender == receiver.
3. `check_currencies_match` → `422 rule_violation` if the amount/sender/receiver currencies differ.
4. **Ownership**: `sender.owner_id != requester_id` → `403 forbidden` (authorization is a business rule, so it lives in the service, not the view).
5. **Redis claim** (`idempotency.claim`, atomic `SET NX`) - see A2 for the "key already exists" branch.
6. First-delivery only (under the claim): `check_accounts_active` → `422 rule_violation` if either account is not `ACTIVE`; then the advisory balance check (A4); then create the row.

Steps 1-4 are pure/immutable checks; the Redis claim is the first mutable-state gate, so a duplicate
short-circuits to a replay before any account-state read (see A2).

### A1. Accepted (new request) → `202 PENDING`
Claim wins. `initiate_transfer` reads the sender balance (advisory), then in **one transaction** writes
`Transfer(PENDING)` + `OutboxEvent(TransferRequested, PENDING)`, then `idempotency.record` binds the key
to the transfer for 48h. Returns `(transfer, created=True)` → `202`. Nothing is posted to the ledger yet.

### A2. Duplicate request (idempotency) → `200` replay / `409` conflict
`claim` returns `False` (the key exists), so `resolve_existing` runs, keyed on a `fingerprint(receiver,
amount, currency)`:

- **Same key, same body, winner finished** → returns the original transfer, `created=False` → `200`. No second transfer, no re-validation of current account state (an account frozen since accept still replays).
- **Same key, different body** → `409 idempotency_key_conflict` (a reused key must carry the same request).
- **Same key, winner still mid-create** → spin-wait ≤ 2s; if it resolves, replay; otherwise `409 idempotency_in_progress` (retry).
- **Claim expired before it resolved** → `409 idempotency_in_progress`.

### A3. Rejected by a guard → `4xx`, no transfer row
Any guard above raises before the create, so no `Transfer` and no outbox event exist. On a guard failure
*after* the claim (accounts-active or balance, first delivery), `initiate_transfer` calls
`idempotency.release` so a corrected retry with the same key is not blocked. An **unexpected** error
(non-domain, non-DRF - e.g. Redis or the DB unreachable) maps to `500 internal_error`; a post-claim
failure still releases the key first. See the full HTTP surface below.

### A4. Insufficient funds at accept (fast-check) → `422 insufficient_funds`
Advisory `LedgerEntry.balance_for(sender)` < amount → `InsufficientFundsError`, key released, no row
created. This fails the obvious cases early; the worker re-checks authoritatively under the account lock
(C3), because the balance can change between accept and processing.

---

## B. Publish (the relay)

`relay_outbox` (beat, 5s) selects PENDING events (`available_at <= now`) with `SELECT ... FOR UPDATE
SKIP LOCKED` so overlapping relay runs never publish the same row twice.

### B1. Normal publish → `PUBLISHED`
- `TransferRequested` → `process_transfer_task.delay(aggregate_id)` (the transfer `public_id`), then mark `PUBLISHED`.
- `TransferCompleted` / `TransferFailed` → marked `PUBLISHED` directly. They are the durable audit trail; in production they would also fan out to a downstream bus, but nothing here consumes them, so publishing is just the state flip.

### B2. Outbox dead-letter → `DEAD`, then replay
If publishing an event raises (e.g. the broker is unreachable):

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> PUBLISHED: publish ok
    PENDING --> PENDING: publish fails, attempts++, back off
    PENDING --> DEAD: attempts reach OUTBOX_MAX_ATTEMPTS (10)
    DEAD --> PENDING: replay_dead_events (operator)
    PUBLISHED --> [*]
```

- Each failure increments `attempts` and pushes `available_at` out (backoff), leaving the event `PENDING` so the next eligible relay retries it.
- After `OUTBOX_MAX_ATTEMPTS` (default 10) failures → `status = DEAD`, an error is logged (the alert hook), and the relay stops retrying it. The `DEAD` rows are the dead-letter queue: parked, never auto-retried.
- Recovery is a deliberate operator action - `manage.py replay_dead_events` (or the admin "replay" action) resets `DEAD → PENDING`, `attempts = 0`, `available_at = now`; the next relay publishes them.
- Because the `TransferRequested` event never published, the transfer stays `PENDING` with nothing posted, until replay drives it forward. Try it: playground → **Dead-letter & replay**.

---

## C. Worker (`process_transfer`)

The worker is idempotent by construction. `process_transfer` first no-ops if the transfer is already
`COMPLETED`/`FAILED`, then compare-and-sets `PENDING → PROCESSING` (increments `attempts`), then runs the
posting in one transaction. `reference = str(public_id)` is the ledger dedup key.

### C1. Completed
`post_double_entry` locks both accounts (see C5), writes the balanced `DEBIT`+`CREDIT`, and in the **same
transaction** the transfer flips to `COMPLETED` and an `OutboxEvent(TransferCompleted)` is written.
Balance is derived from the entries; nothing mutates a balance column.

### C2. Duplicate delivery (redelivery) → no-op
At-least-once delivery means the same task can arrive twice. The second run's insert hits
`UNIQUE(reference, direction)` on `ledger_entries` → `IntegrityError`. `process_transfer` confirms the
entries already exist and returns the existing transfer - no double-post, no second event. (A different
`IntegrityError` is re-raised so the task can retry.) Covered by `test_process_idempotent_on_redelivery`
and `test_concurrent_double_process_posts_once`.

### C3. Insufficient funds at processing → `FAILED(insufficient_funds)`
The funds were spent between accept and processing. Under the account lock, `post_double_entry` sees a
USER debit that would go negative → `InsufficientFundsError` (a `DomainError`). No ledger row is written;
`_fail_transfer` compare-and-sets `→ FAILED(insufficient_funds)` and emits `TransferFailed`. This is a
business outcome, not a task failure - the task does **not** retry.

### C4. Account frozen/closed after accept → `FAILED(rule_violation)`
`post_double_entry(require_active=True)` re-checks account status under the lock. A non-`ACTIVE` account
→ `RuleViolationError` → `FAILED(rule_violation)` + `TransferFailed`, same terminal-business path as C3.
Covered by `test_process_fails_on_account_frozen_after_accept`.

### C5. Concurrency / no double-spend
Two concerns, two mechanisms:

- **Lock ordering**: `post_double_entry` locks each account with a separate `select_for_update().get()` iterated in Python `sorted(id)` order - never a single `ORDER BY ... FOR UPDATE` (Postgres takes row locks during the scan, before any sort, so that can still deadlock on concurrent `A→B` / `B→A`). Same order for every poster = deadlock-free.
- **No double-spend**: the lock serializes the balance read-modify-write; the in-lock no-overdraft check rejects the loser. Two concurrent full-balance debits → exactly one `COMPLETED`, one `FAILED`. Two concurrent deliveries of the *same* transfer → one posts, the other no-ops via C2. Covered by `test_concurrent_debits_cannot_double_spend`, `test_ledger_stays_consistent_under_concurrent_transfers`.

### C6. Poison message (unexpected/infra error) → retry, then `FAILED(processing_error)`
An error that is **not** a domain outcome (e.g. the DB is down) propagates out of `process_transfer`.
`process_transfer_task` (`max_retries=5`) retries with exponential backoff (`min(60, 2^retries)s`). When
retries are exhausted, `dead_letter_transfer` sets `FAILED(processing_error)` and logs an alert, so a
poison message cannot loop forever. Covered by `test_process_transfer_task_dead_letters_poison_message`.

> Two distinct dead-letter mechanisms: **B2** is the *outbox* DLQ (an event that cannot be published →
> `DEAD`, replayable). **C6** is the *worker* DLQ (a task that keeps failing on infra errors → the
> transfer goes terminally `FAILED(processing_error)`). Domain outcomes (C3/C4) are never dead-lettered -
> they are successful business results that happen to be `FAILED`.

---

## D. Backstops (Celery beat)

### D1. Sweeper recovery → re-enqueue
If the worker crashes after `PENDING → PROCESSING` but before posting (or a task is simply lost),
`sweep_stuck_transfers` (60s) re-enqueues every transfer in `PENDING`/`PROCESSING` older than
`STUCK_AFTER_SECONDS` (300s). Re-driving is safe because `process_transfer` is idempotent (C1/C2), so a
transfer that actually did post just no-ops. Covered by `test_sweeper_recovers_crashed_processing_transfer`.

### D2. Reconciliation → detect, never fix
`reconcile_task` (300s, also `manage.py reconcile`) verifies, from `ledger_entries`:
per-account `balance_after` = running signed sum (USER never negative), per-`reference` (per-movement)
zero-sum, and system-wide `SUM(credits) == SUM(debits)` per currency. `reconcile()` is pure and **never
mutates the ledger**; each pass persists a `ReconciliationRun` audit row (`ok` / `violation_count` /
`violations`) so there is durable proof the check ran and what it found, and any violations are logged
for alerting.

**Beat tasks under infra outages**: all three (relay, sweeper, reconcile) are safe if the DB or broker is
down - the run fails loudly (Celery logs it) with no partial state change (relay's `FOR UPDATE SKIP
LOCKED` batch rolls back, the sweeper only enqueues, reconcile is read-only) and self-heals on the next
tick. At-least-once redelivery of a beat task is a benign idempotent re-run.

---

## Failure surface (synchronous HTTP)

Every failure the API can return. All except the last row are wrapped in the standard error envelope
`{"error": {"code", "message", "details"?}}` by `apps/common/exceptions.py::exception_handler`.

| HTTP | code | Trigger |
|---|---|---|
| 400 | `bad_request` | Missing `Idempotency-Key` (`HasIdempotencyKey`), or an unparseable JSON body (`JSON parse error - …`) |
| 401 | `unauthorized` | No / invalid auth token |
| 403 | `forbidden` | Not the sender's owner on create (service check); not a party to the transfer on `GET /transfers/{id}/` (`IsTransferParty`) |
| 404 | `not_found` | Unknown `sender`/`receiver` account (create); unknown transfer `public_id` (detail - raised **before** the party check so a non-party can't distinguish "missing" from "not yours") |
| 405 | `method_not_allowed` | Wrong verb (non-POST on create, non-GET on detail) |
| 406 | `not_acceptable` | `Accept` header incompatible with the JSON renderer |
| 409 | `idempotency_key_conflict` / `idempotency_in_progress` | Reused key with a different body / winner still mid-create (A2) |
| 415 | `unsupported_media_type` | Request body is not JSON |
| 422 | `validation_error` | Malformed body / unknown or bad currency (serializer; `details` carries the field errors) |
| 422 | `rule_violation` | amount ≤ 0, same account, or currency mismatch |
| 422 | `insufficient_funds` | Sender balance < amount at accept (advisory fast-check, A4) |
| 429 | `rate_limited` | Over the per-user transfer throttle (`Retry-After` preserved) |
| 500 | `internal_error` | Any non-domain, non-DRF exception (Redis/DB unreachable, a bug). A bare `DomainError` left at its base defaults also lands here |
| 404 (plain) | *(no envelope)* | A non-UUID `{id}` segment fails the `<uuid:public_id>` route → Django's default 404 - the one error **not** wrapped in the envelope, because it never reaches DRF |

Async failures are terminal in the transfer/event **state**, not HTTP: `FAILED(insufficient_funds |
rule_violation | processing_error)` (C3/C4/C6) and the event `DEAD` (B2). See the coverage table below.

---

## Transfer state, end to end

```mermaid
stateDiagram-v2
    [*] --> PENDING: initiate_transfer (A1)
    PENDING --> PROCESSING: worker claim (C)
    PROCESSING --> COMPLETED: double-entry posted (C1)
    PROCESSING --> FAILED: insufficient_funds (C3), rule_violation (C4), processing_error (C6)
    PENDING --> PROCESSING: sweeper re-drive (D1)
    COMPLETED --> [*]
    FAILED --> [*]
```

A financial operation always ends `COMPLETED`, `FAILED`, or (for its event) `DEAD` - never silently
dropped. Defensive edge: a worker task handed a `public_id` with **no** `Transfer` row (unreachable in
normal operation - the relay/sweeper only enqueue ids that were committed) is **logged as an error and
dropped immediately** rather than retried, since it can never succeed; it writes no ledger rows, so
reconciliation is unaffected. Covered by `test_process_unknown_public_id_is_dropped_not_retried`.

## Idempotency, in layers

1. **Client → API (Redis, `SET NX`, 48h)**: one transfer per `(sender, Idempotency-Key)`; a retry replays (A2). Redis is the sole client-dedup store, so run it with AOF persistence in production.
2. **Worker → ledger (`UNIQUE(reference, direction)`)**: exactly-once posting; a redelivered job's insert is a no-op (C2). This is a DB integrity rule, atomic with the insert - not moved to Redis, because a check-then-post in Redis is not atomic with the DB write.
3. **Account row locks**: stop concurrent transfers overspending (C5).

**Known Redis-only crash windows** (the deliberate trade in DESIGN.md §8, not bugs): if the API process
dies between the DB commit and `idempotency.record`, the key stays `PENDING` and self-heals after the
60s claim TTL - a retry after that could create a second transfer. The same applies if `record` itself
raises after the commit (Redis down at that instant): the client sees a `500` even though the transfer is
durably committed and will still be relayed and processed, and the unbound key can let a same-key retry
duplicate once the TTL lapses. Closing this fully needs a durable DB idempotency binding (a
`UNIQUE(sender_id, idempotency_key)` on `transfers`), which we intentionally do not add so client
idempotency stays Redis-only.

## Flow → outcome → coverage

| Flow | Trigger | Terminal state | Test |
|---|---|---|---|
| A1 Accept | valid new request | `202 PENDING` | `test_initiate_creates_pending_and_outbox` |
| A2 Replay | same key, same body | `200`, same id | `test_initiate_duplicate_key_replays`, `test_api_post_transfer_duplicate_key_replays_200` |
| A2 Conflict | same key, different body | `409 idempotency_key_conflict` | `test_api_idempotency_key_conflict_on_different_body` |
| A2 Frozen-then-replay | freeze after accept, replay | `200` (not 422) | `test_initiate_replay_after_account_frozen_still_replays` |
| A3 Auth | not the sender's owner | `403 forbidden` | `test_api_cannot_transfer_from_unowned_account` |
| A4 Funds (sync) | amount > balance at accept | `422 insufficient_funds`, no row | `test_initiate_insufficient_balance_fails_fast` |
| B1 Publish | relay picks up event | `PUBLISHED` → enqueued | `test_relay_enqueues_transfer_requested_and_marks_published` |
| B2 Outbox DLQ | publish keeps failing | event `DEAD` → replay | `test_relay_dead_letters_after_max_attempts`, `test_replay_dead_events_resets_to_pending`, playground `test_dead_letter_then_replay_recovers` |
| C1 Complete | worker posts | `COMPLETED` | `test_process_completes_and_moves_balance`, `test_end_to_end_initiate_relay_process` |
| C2 Redelivery | duplicate task | no-op | `test_process_idempotent_on_redelivery`, `test_concurrent_double_process_posts_once` |
| C3 Funds (async) | funds gone by processing | `FAILED(insufficient_funds)` | `test_process_marks_failed_when_funds_gone` |
| C4 Frozen (async) | account frozen after accept | `FAILED(rule_violation)` | `test_process_fails_on_account_frozen_after_accept` |
| C5 Concurrency | parallel debits | one `COMPLETED`, rest `FAILED` | `test_concurrent_debits_cannot_double_spend` |
| C6 Worker DLQ | infra error, retries out | `FAILED(processing_error)` | `test_process_transfer_task_dead_letters_poison_message` |
| D1 Sweeper | stuck PENDING/PROCESSING | re-enqueued → `COMPLETED` | `test_sweeper_recovers_crashed_processing_transfer` |
| D2 Reconcile | scheduled integrity check | violations logged | `test_reconcile_*` |
