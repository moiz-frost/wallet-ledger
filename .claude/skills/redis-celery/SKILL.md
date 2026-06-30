---
name: redis-celery
description: >
  How to wire Celery with Redis as the broker for reliable, idempotent async processing in this
  Django wallet/ledger service — paired with the transactional outbox + inbox. Use this skill whenever
  working on Celery tasks, the outbox relay, the beat sweeper, task retries/backoff, dead-lettering,
  queue configuration, visibility timeout, acks_late, or any background/async money-movement
  processing. Apply it even when the user just says "add a background job", "enqueue this", "process
  this async", "make the worker retry", or mentions Celery, Redis, workers, or beat — the financial
  correctness rules here are easy to get subtly wrong.
---

# Redis + Celery for the wallet/ledger service

## The one principle

**The broker is a delivery mechanism, not the source of truth. Postgres is the truth.** Redis can lose,
duplicate, or redeliver a message. We make that safe with two rules that together give **exactly-once
*effect* on at-least-once delivery**:

1. **At-least-once delivery** — never lose a task (outbox + `acks_late`).
2. **Idempotent consumers** — never apply a task twice (the `inbox_events` dedup table).

If you ever find yourself relying on "Redis will deliver this exactly once," stop — it won't. Lean on
the DB.

## Config (settings)

```python
CELERY_BROKER_URL = env("REDIS_URL")
CELERY_RESULT_BACKEND = "django-db"          # via django-celery-results — queryable, durable.
                                             # (Plain Redis backend has a TTL and isn't an audit log.)

CELERY_BROKER_TRANSPORT_OPTIONS = {
    # CRITICAL with a Redis broker: if a task isn't acked within this window, Redis REDELIVERS it.
    # Must exceed your longest task runtime + retry spacing, or you get silent double-delivery.
    "visibility_timeout": 3600,
}

CELERY_TASK_ACKS_LATE = True                 # ack AFTER the task succeeds, not on receipt →
                                             # a crashed worker's task is redelivered, not lost.
CELERY_TASK_REJECT_ON_WORKER_LOST = True     # worker killed mid-task → requeue (don't mark succeeded).
CELERY_WORKER_PREFETCH_MULTIPLIER = 1        # fair dispatch — don't let one worker hoard money tasks.
CELERY_TASK_ACKS_ON_FAILURE_OR_TIMEOUT = True
```

`acks_late=True` is the whole game: it turns Celery+Redis into at-least-once. The cost is that **every
task must be idempotent** (see below) — because a task that does its work then crashes before acking
*will run again*.

## Never enqueue inside the request transaction

The dual-write trap: if you `task.delay()` inside a request and the DB transaction rolls back, you've
enqueued a phantom job; if you commit then crash before `delay()`, you've lost the job. Two correct
options, in order of preference:

1. **Transactional outbox (preferred here):** write the `outbox_events` row in the **same txn** as the
   state change. A relay (below) enqueues it. This also recovers lost jobs and is our audit log.
2. **`transaction.on_commit`:** `transaction.on_commit(lambda: task.delay(...))` — enqueues only after
   commit. Fixes the phantom-job half but NOT the committed-then-crashed-before-enqueue half, so the
   outbox is stronger. Use `on_commit` only for non-critical fire-and-forget side effects.

**Never** call `.delay()`/`.apply_async()` directly from a view or service mid-transaction for
money-movement work.

## The relay (django-celery-beat, every ~1s)

Turns committed outbox rows into Celery tasks. Generic — dispatches by `event_type`.

```python
@shared_task
def relay_outbox():
    for evt in outbox.claim_pending(limit=100):     # SELECT ... FOR UPDATE SKIP LOCKED
        dispatch_by_type(evt)                        # enqueue the right task onto the right queue
        outbox.mark_published(evt)                   # pending → published
```

`SKIP LOCKED` lets multiple relay runs not collide. The relay only *publishes*; it never does business
logic.

## Idempotent consumers (the inbox)

Every task's effect must be guarded by the inbox, **in the same transaction as the side effect** — this
is what makes redelivery safe and is also our in-DB **ack** (marking the outbox row `confirmed`).

```python
# in the SERVICE (services own the transaction; tasks are thin wrappers)
def process_transfer(event_id, transfer_id):
    with transaction.atomic():
        try:
            InboxEvent.objects.create(event_id=event_id, consumer="process_transfer")
        except IntegrityError:
            return                                   # already processed → no-op (redelivery)
        # ... claim PROCESSING, lock accounts by id, re-check balance, post double-entry,
        #     set transfers.status, emit next outbox event ...
        outbox.mark_confirmed(event_id)              # the ACK — sweeper now skips it
```

The task itself stays thin:

```python
@shared_task(bind=True, acks_late=True, queue="money",
             autoretry_for=(OperationalError,), retry_backoff=True,
             retry_backoff_max=300, retry_jitter=True, max_retries=5)
def process_transfer_task(self, event_id, transfer_id):
    transfers.process_transfer(event_id=event_id, transfer_id=transfer_id)
```

## The sweeper (django-celery-beat, periodic) + dead-letter

Recovers anything the relay published but no consumer confirmed (worker crash, lost ack, Redis drop).

```python
@shared_task
def sweep_outbox():
    for evt in outbox.claim_unconfirmed_past_ttl(limit=100):   # published, confirmed_at IS NULL, stale
        if evt.attempts >= MAX_ATTEMPTS:
            outbox.mark_dead(evt)                              # → 'dead'
            alert("outbox event dead-lettered", evt)           # PAGE someone — money is stuck
        else:
            dispatch_by_type(evt)
            outbox.bump_attempt(evt)                           # attempts++, push next_attempt_at out
```

Because consumers are idempotent, re-dispatching a maybe-already-processed event is harmless.

**Dead-letter rule:** a financial event ends in a business outcome (`COMPLETED`/`FAILED`) or **`dead`**
(alerted, manually inspect + replay). It is **never silently dropped**. For task-level exhaustion, a
base task class makes this explicit:

```python
class MoneyTask(Task):
    def on_failure(self, exc, task_id, args, kwargs, einfo):
        # fires only after retries are exhausted
        alert("money task dead-lettered", task_id=task_id, exc=exc)
```

Distinguish a **business failure** (insufficient funds → the service returns/sets `FAILED`, the task
**succeeds**) from an **infrastructure failure** (DB down → raise → retry/backoff → eventually
dead-letter). Don't retry business failures.

## Queue separation

Money-movement must never be starved by bulk/low-value work.

```python
CELERY_TASK_ROUTES = {
    "transfers.tasks.process_transfer_task": {"queue": "money"},
    "events.tasks.relay_outbox":             {"queue": "money"},
    "*.notify_*":                            {"queue": "default"},
}
# run a dedicated worker fleet for `money` with reserved capacity:
#   celery -A app worker -Q money -c 4 --prefetch-multiplier 1
#   celery -A app worker -Q default -c 8
```

## Gotchas (the ones that bite in production)

- **Visibility-timeout double-delivery (Redis broker only):** if a task runs longer than
  `visibility_timeout`, Redis redelivers it to *another* worker while the first is still running →
  concurrent duplicate execution. Set `visibility_timeout` well above your slowest task+retry, and rely
  on the inbox + DB locks so even a duplicate can't double-apply.
- **`acks_late` REQUIRES idempotency.** Turning it on without idempotent tasks trades "lost on crash"
  for "applied twice on crash" — worse for money. They go together, always.
- **Prefork vs solo:** the default prefork pool forks processes — fine, but each child needs its own DB
  connection (Django handles this; don't share connections across the fork). Use `solo` only for
  debugging.
- **Don't trust task return values as state.** The transfer's truth is `transfers.status` in Postgres,
  not the Celery result. The result backend is for debugging/observability.
- **Beat must be a single instance.** Run exactly one `celery beat` (or use a leader lock) — multiple
  beats double-fire the relay/sweeper. (The relay/sweeper are idempotent, so it's safe but wasteful.)
- **`max_retries` exhaustion is not the end of the story for money.** Pair it with the sweeper +
  dead-letter so an exhausted task still gets recovered or escalated, never just dropped.

## Checklist before shipping a Celery change

- [ ] Task is idempotent (guarded by `inbox_events` in the same txn as its effect)?
- [ ] `acks_late=True` and the work is safe to run twice?
- [ ] Enqueued via the outbox/relay (or `on_commit`), never directly mid-transaction?
- [ ] `visibility_timeout` > slowest task + retry window?
- [ ] Money task on the `money` queue with reserved capacity?
- [ ] Infra failures retry with backoff; business failures do **not** retry?
- [ ] Exhaustion path alerts (dead-letter), never silently drops?
- [ ] Beat runs as a single instance?
