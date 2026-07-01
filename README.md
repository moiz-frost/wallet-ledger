# Wallet & Ledger Platform

An event-driven wallet backend: **asynchronous, idempotent account-to-account transfers** on an
immutable **double-entry ledger**. Django + DRF + Celery + Redis + Postgres.

Correctness and auditability over cleverness — this is a money system. The deep design rationale is in
[AGENTS.md](AGENTS.md) (architecture + invariants) and [DESIGN.md](DESIGN.md) (decision log). This
README is the practical entry point.

## Quickstart

```bash
docker compose up            # db, redis, web (auto-migrates), two workers, beat
```

- API: http://localhost:8000/api/v1/
- Interactive docs (Swagger UI): http://localhost:8000/api/v1/docs/ · OpenAPI schema: `/api/v1/schema/`

Create a user and an API token:

```bash
docker compose exec web python manage.py createsuperuser
docker compose exec web python manage.py drf_create_token <username>
```

Every request needs `Authorization: Token <token>`.

## Explore & observe

Four ways to poke at a running stack and see what happens end to end:

| URL | What |
|---|---|
| http://localhost:8000/playground/ | **Interactive tester** (DEBUG-only) — one-click scenarios (happy, insufficient funds, idempotency replay, concurrency/no-double-spend, rate limit, sweeper recovery, reconciliation). Each provisions its own funded demo user and renders the transfer + its ledger legs + emitted events + job status. |
| http://localhost:8000/admin/ | **Django admin** — browse accounts, transfers, ledger entries, outbox events. A transfer's detail page drills into its ledger legs and events. Needs a superuser (`createsuperuser`). |
| http://localhost:5555 | **Flower** — Celery tasks, queues, and worker liveness. |
| http://localhost:8000/api/v1/docs/ | **Swagger UI** — drive the raw API with your own token. |

The playground and its dev endpoints 404 when `DEBUG=False` — they never exist in a production build.

## Running the tests

```bash
docker compose exec web pytest -q
```

Concurrency tests use a real DB (`transactional_db`) so `select_for_update` actually engages. The
headline test — N threads racing one account funded for a single transfer → exactly one `COMPLETED` —
is the strongest single proof of correctness.

## API

All paths under `/api/v1/`, all responses in a standard envelope: `{"data": …}` on success,
`{"error": {"code", "message"}}` on failure.

| Method | Path | Purpose | Returns |
|---|---|---|---|
| `GET` | `/accounts/{id}/balance/` | current balance (owner only) | `200` |
| `GET` | `/accounts/{id}/ledger/` | ledger history, keyset-paginated (owner only) | `200` |
| `POST` | `/transfers/` | initiate transfer (idempotent) | **async `202`** |
| `GET` | `/transfers/{id}/` | transfer status (party only) | `200` |

`POST /transfers/` requires an `Idempotency-Key` header; a duplicate key **replays** the original
transfer (`200`) rather than creating a second. Response:
`{"data": {"transfer_id": "<uuid>", "status": "PENDING"}}` — poll `GET /transfers/{id}/` for the outcome.

`GET /accounts/{id}/ledger/` returns `{"data": {"items": [...], "next_cursor": <id|null>}}`; pass
`?cursor=<next_cursor>` for the next page.

## How it works

- **Double-entry ledger** — money moves only by appending balanced debit/credit rows; balance is
  *derived* from the latest `balance_after`, never stored or mutated.
- **Async pipeline** — `POST /transfers` accepts synchronously (fast balance pre-check) and writes a
  `TransferRequested` outbox row in the same txn. A Celery-beat **relay** enqueues it; a worker posts the
  double-entry and finalises `COMPLETED`/`FAILED`. A **sweeper** re-enqueues crashed transfers.
- **Idempotency at three layers** — client key `UNIQUE(sender, idempotency_key)`; ledger-level
  `UNIQUE(reference, direction)` makes worker posting exactly-once under duplicate delivery; inbox
  `(event_id, consumer)` for future downstream consumers.
- **Concurrency** — accounts locked with a per-row `select_for_update().get()` in ascending-id order
  (deadlock-safe); no-overdraft re-checked inside the lock.
- **Reconciliation** — `manage.py reconcile` (also a beat job) walks the ledger for per-account balance
  consistency, per-transaction zero-sum, and system-wide credits == debits.
- **Security** — token auth; owner-only access (no IDOR); per-user rate limiting on `POST /transfers`;
  append-only ledger enforced at the DB layer in production via
  [`ops/ledger-append-only.sql`](ops/ledger-append-only.sql).
- **Observability** — a correlation id (`X-Request-ID`, honored from the client) is bound per request
  and, in the worker, to the `transfer_id`, so structured logs trace a transfer across API and worker.

## Operational commands

```bash
docker compose exec web python manage.py reconcile        # ledger integrity check (exit 1 on violations)
docker compose exec web python manage.py spectacular      # dump the OpenAPI schema
docker compose exec -T db psql -U wallet -d wallet_ledger < ops/ledger-append-only.sql   # append-only role (prod)
```

## Layout

```
apps/
  accounts/   accounts + balance/ledger APIs
  ledger/     ledger_entries + double-entry posting service + reconciliation
  transfers/  transfers + transfer API + the async worker
  events/     outbox/inbox models + relay + sweeper
  common/     envelope, exceptions, throttling, observability
  playground/ DEBUG-only interactive tester (page + dev endpoints)
config/       settings, urls, celery
ops/          operational SQL (append-only DB role)
```
