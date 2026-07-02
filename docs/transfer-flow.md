# Transfer flow - initiate to completion

Sequence from a client `POST` through async processing to a completed ledger posting.
Reasoning lives in AGENTS.md §6–§8 and DESIGN.md §5–§6.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API (web)
    participant DB as Postgres
    participant R as Redis (broker)
    participant WD as worker-default
    participant WT as worker-transfers

    C->>A: 1. POST /transfers (+ Idempotency-Key)
    A->>DB: 2. one txn - Transfer(PENDING) + Outbox(TransferRequested)
    A-->>C: 3. 202 · PENDING
    Note over C,WT: async - runs in the workers, decoupled from the request
    WD->>DB: 4. relay (beat, every 5s) - read PENDING outbox
    WD->>R: 5. enqueue process_transfer_task → transfers queue
    WD->>DB: 6. mark outbox PUBLISHED
    R->>WT: 7. deliver process_transfer_task
    WT->>DB: 8. claim PENDING → PROCESSING (compare-and-set, own txn)
    WT->>DB: 9. txn - lock accounts, post DEBIT+CREDIT (exactly-once via UNIQUE(reference,direction)) → COMPLETED + Outbox(TransferCompleted)
    WT->>R: 10. ack (acks_late)
    C->>A: 11. GET /transfers/{id} → COMPLETED
```

**Locks** - step 8 is a compare-and-set on status (no transfer-row lock); step 9 locks both account
rows in sorted id order (serializes the balance read-modify-write; sorted order avoids `A→B`/`B→A`
deadlock). Locks release when the transaction commits.

**Idempotency (layers)** - the client `Idempotency-Key` is deduped in **Redis** (`SET NX`, 48h TTL) so
step 2 is one-transfer-per-request; `UNIQUE(reference, direction)` on `ledger_entries` makes step 9
exactly-once even under redelivery (a duplicate insert is a no-op); the account locks stop concurrent
transfers overspending.

**Reliability** - delivery is at-least-once (`acks_late` + Redis visibility timeout emulated by Kombu),
so tasks are idempotent. `sweep_stuck_transfers` (beat, 60s) re-enqueues transfers stuck
`PENDING`/`PROCESSING` with nothing posted (worker-crash / lost-task backstop).
