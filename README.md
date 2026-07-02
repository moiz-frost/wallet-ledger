# Wallet & Ledger Platform

An event-driven wallet backend: **asynchronous, idempotent account-to-account transfers** on an
immutable **double-entry ledger**. Django + DRF + Celery + Redis + Postgres.

Correctness and auditability over cleverness - this is a money system. The full architecture,
data-model rationale, event flow, failure handling, scaling, and security live in
**[DESIGN.md](DESIGN.md)**; `AGENTS.md` is the implementation contract (money rules + exact schema).
This README is the practical entry point.

📄 **[document.pdf](document.pdf)** - the complete documentation as a single PDF (this README, PRD,
DESIGN, AGENTS, transfer flows, testing guide, and AI usage merged, with rendered diagrams).

## Setup

Prerequisites: **Docker + Docker Compose**. Nothing else - Python, Postgres, and Redis all run in
containers.

```bash
docker compose up   # db, redis, web (auto-migrates), worker-transfers, worker-default, beat, flower
```

That's the whole stack. `web` runs migrations on start, so there's no separate migrate step. Services:

| Service | Port (host) | Role |
|---|---|---|
| `web` | 8000 | Django/DRF API (dev server) |
| `db` | 5432 (loopback) | PostgreSQL |
| `redis` | 6379 (loopback) | Celery broker + rate-limit cache |
| `worker-transfers` | - | Celery worker, `transfers` queue (money hot-path) |
| `worker-default` | - | Celery worker, `default` queue (relay / sweeper / reconcile) |
| `beat` | - | Celery scheduler |
| `flower` | 5555 (loopback) | Celery monitoring UI |

Configuration is environment-driven (see `docker-compose.yml` / `config/settings.py`): `DATABASE_URL`,
`REDIS_URL`, `CACHE_URL`, `SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS`, `TRANSFERS_THROTTLE_RATE`.

Create a user + API token (every request needs `Authorization: Token <token>`):

```bash
docker compose exec web python manage.py createsuperuser
docker compose exec web python manage.py drf_create_token <username>
```

## Running the API

The API is the `web` service - already up after `docker compose up`, serving
http://localhost:8000/api/v1/. To run it standalone (Postgres + Redis reachable, env set):

```bash
python manage.py migrate
python manage.py runserver 0.0.0.0:8000   # development
gunicorn config.wsgi                       # production
```

## Running the worker

Transfers are processed **asynchronously**, so the API is only useful with the workers running.
`docker compose up` starts all three; to run them yourself (project root, Postgres + Redis reachable):

```bash
celery -A config worker -Q transfers -l info   # money hot-path - processes transfers
celery -A config worker -Q default   -l info   # maintenance - outbox relay, sweeper, reconciliation
celery -A config beat -l info                  # scheduler - relay (5s), sweeper (60s), reconcile (300s)
```

- The **`transfers`** queue is dedicated to money movement so it's never blocked behind maintenance
  work. Scale it independently: `docker compose up -d --scale worker-transfers=4`.
- The **`default`** queue runs the beat-driven tasks (relay / sweeper / reconcile).
- **`beat`** must run (exactly one instance), or nothing gets relayed, swept, or reconciled.

## API documentation

Interactive: **Swagger UI at http://localhost:8000/api/v1/docs/** (OpenAPI schema at
`/api/v1/schema/`). All paths are under `/api/v1/`; every response uses a standard envelope -
`{"data": …}` on success, `{"error": {"code","message"}}` on failure.

| Method | Path | Purpose | Auth | Returns |
|---|---|---|---|---|
| `POST` | `/accounts/` | create an account (owned by caller; server-generated `account_id`) | user | `201` |
| `POST` | `/transfers/` | initiate transfer (idempotent, async) | owner of sender | `202` (`200` on replay) |
| `GET` | `/transfers/{id}/` | transfer status | party | `200` |
| `GET` | `/accounts/{id}/balance/` | current balance | owner | `200` |
| `GET` | `/accounts/{id}/ledger/` | ledger history (keyset-paginated) | owner | `200` |

- **`POST /transfers/`** requires an `Idempotency-Key` header (`400` if missing). Body:
  `{sender_account_id, receiver_account_id, amount_minor, currency}`. Returns
  `{"data": {"transfer_id": "<uuid>", "status": "PENDING"}}`; a duplicate key **replays** the original
  (`200`, not a second transfer). Poll `GET /transfers/{id}/` for the outcome.
- **`GET /accounts/{id}/ledger/`** → `{"data": {"items": [...], "next_cursor": <id|null>}}`; pass
  `?cursor=<next_cursor>` for the next page. Each item carries `direction`, `amount_minor`, `currency`,
  `balance_after`, `reference`, `created_at`.

Error codes → HTTP: `bad_request` 400 · `validation_error` / `rule_violation` / `insufficient_funds`
422 · `unauthorized` 401 · `forbidden` 403 · `not_found` 404 · `rate_limited` 429.

## Assumptions

1. **Same-currency only** (no FX) - currency is validated synchronously before enqueue.
2. **Accounts are created via `POST /accounts`** (owned by the caller) or admin/seed; the public
   `account_id` is a **server-generated** UUIDv7, not client-supplied. There is no separate
   user-registration flow. Wallets are funded from a SYSTEM clearing account.
3. **Auth is a simple token** (per the brief) - no registration, refresh, or RBAC; one token = one user.
4. **Money is integer minor units** (fils/cents); the client sends `amount_minor`. No float/decimal money.
5. **Single Postgres primary, single region** - strong consistency over throughput; read replicas /
   sharding are designed-for ([DESIGN.md](DESIGN.md) §6), not deployed.
6. **Only the core transfer is in scope.** Topup and reverse are out of scope (the reversal scaffolding
   was removed to keep the model to what's built).
7. **Idempotency is Redis-backed** (`SET NX`, 48h TTL) - Redis is the *sole* dedup store, so production
   must run it with AOF persistence; a key lost inside the window could allow a duplicate transfer. The
   worker's exactly-once posting (ledger `UNIQUE(reference, direction)`) is unaffected.
8. **Redis is trusted "enough" as a broker**, backstopped by DB-as-source-of-truth + a reconciliation
   job - the broker delivers work, the DB holds truth.
9. **The local stack runs with `DEBUG=True`.** Production hardening (real `SECRET_KEY`, SSL/HSTS, the
   restricted append-only DB role, tight `ALLOWED_HOSTS`) is gated on `DEBUG=False` and documented, not
   the default local posture.

## Trade-offs

The full decision log - each with its rejected alternative - is in
**[DESIGN.md §8](DESIGN.md)**. The load-bearing ones:

| Decision | Chosen | Over | Why / cost |
|---|---|---|---|
| Deployment | Single-domain modular monolith | Microservices | No distributed txn for atomic debit+credit; lose independent deploy/scale. |
| Balance | Derived from `balance_after` | Mutable balance column | Append-only, drift-free, free history; a balance read is a latest-entry lookup, not O(1). |
| Event delivery | Transactional outbox | Direct enqueue | No lost/rolled-back events + a durable audit log; cost is more moving parts (relay/sweeper). |
| Idempotency | Redis `SET NX`, 48h TTL; duplicate → replay, 409 on conflicting body | DB unique / idempotency table | Throughput + bounded memory; Redis-only, so needs AOF (a lost key could double-create). |
| Concurrency | Pessimistic per-row lock, ascending-id order | Optimistic / advisory locks | Deadlock-safe; serializes a hot account (the write ceiling). |
| DB constraints | Minimal - validate in app, keep only integrity/dedup constraints | Full DB constraints | Throughput + shard-friendly; relies on app code + reconciliation. Kept: `account_id` unique, ledger `UNIQUE(reference,direction)`, `amount_minor > 0`. |
| Consistency | Strong (single primary + locks) | Eventual / sharded up front | Correct for money; shard only when scale genuinely demands it. |

---

## Explore & observe

Four ways to poke at a running stack and see what happens end to end:

| URL | What |
|---|---|
| http://localhost:8000/playground/ | **Interactive tester** (DEBUG-only) - one-click scenarios (happy, insufficient funds, idempotency replay, concurrency/no-double-spend, rate limit, sweeper recovery, reconciliation). Each provisions its own funded demo user and renders the transfer + its ledger entries + emitted events + job status. |
| http://localhost:8000/admin/ | **Django admin** - browse accounts, transfers, ledger entries, outbox events. A transfer's detail page drills into its ledger entries and events. Needs a superuser - see below. |
| http://localhost:5555 | **Flower** - Celery tasks, queues, and worker liveness. |
| http://localhost:8000/api/v1/docs/ | **Swagger UI** - drive the raw API with your own token. |

The playground and its dev endpoints 404 when `DEBUG=False` - they never exist in a production build.
All host ports (web, Flower) bind to `127.0.0.1` only, so a DEBUG stack is never exposed to the LAN.

### Admin login

The stack seeds **no** superuser. Create your own interactively:

```bash
docker compose exec web python manage.py createsuperuser
```

Or mint a throwaway `admin` / `admin` for local use (idempotent):

```bash
docker compose exec -T web python manage.py shell -c "from django.contrib.auth import get_user_model; U=get_user_model(); u,_=U.objects.get_or_create(username='admin', defaults={'is_staff':True,'is_superuser':True}); u.is_staff=u.is_superuser=True; u.set_password('admin'); u.save()"
```

### Demo users

You don't hand-create accounts for the playground. Each scenario calls `POST /playground/api/bootstrap`,
which provisions a fresh user (`demo_<random>`), a DRF token, a SYSTEM clearing account, and a funded
sender/receiver pair - see `_provision()` in [apps/playground/views.py](apps/playground/views.py). Demo
users are regular users, so they drive the API but **cannot** log into `/admin/` (which needs staff).

## Running the tests

```bash
docker compose exec web pytest -q
```

Concurrency tests use a real DB (`transactional_db`) so `select_for_update` actually engages. The
headline test - N threads racing one account funded for a single transfer → exactly one `COMPLETED` -
is the strongest single proof of correctness.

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
  events/     outbox model + relay + sweeper + dead-letter
  common/     envelope, exceptions, throttling, observability
  playground/ DEBUG-only interactive tester (page + dev endpoints)
config/       settings, urls, celery
ops/          operational SQL (append-only DB role)
```
