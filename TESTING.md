# Manual Testing Guide

Hands-on walkthrough to verify every endpoint and scenario yourself. Two paths:

- **Path A - Playground (fastest):** point-and-click, renders the full picture (transfer + ledger entries +
  events + job status). Best for the scenarios.
- **Path B - curl:** exercises the real REST API directly. Best for checking the contract + status codes.

Automated tests (`docker compose exec web pytest -q`) already cover all of this; this guide is for
seeing it by hand.

---

## 0. Start the stack

```bash
cd wallet-ledger
docker compose up          # db, redis, web (auto-migrates), worker-transfers, worker-default, beat, flower
```

Wait until `web` logs `Starting development server at http://0.0.0.0:8000/`. Everything below assumes the
stack is up.

---

## Path A - Playground (recommended first pass)

Open **http://localhost:8000/playground/** and click each scenario. Each one provisions its own funded
demo user, so there is no setup. Verify:

| Scenario | Expect |
|---|---|
| Happy transfer | status `COMPLETED`; ledger shows a `DEBIT` (sender) + `CREDIT` (receiver); events `TransferRequested` → `TransferCompleted` |
| Insufficient funds | synchronous `422`, **no** transfer row created |
| Idempotency replay | first `202`, replay `200`, **same** `transfer_id` |
| Concurrency / no double-spend | 5 fired, **exactly 1** `COMPLETED`, the rest `FAILED` |
| Rate limit | some accepted, then `429` (dev limit 15/min) |
| Sweeper recovery | a `PROCESSING`-stuck transfer → after sweep → `COMPLETED` |
| Reconciliation | "Reconciliation OK - all rules hold" |

That single page exercises the whole system end to end. The rest of this guide is the raw API.

---

## Path B - curl against the API

### 1. Get an auth token

```bash
# create a superuser (or reuse admin/admin), then mint a DRF token
docker compose exec web python manage.py createsuperuser
docker compose exec web python manage.py drf_create_token <your-username>
```

Copy the token and export it (every request needs it):

```bash
export TOK="<paste-token>"
export API="http://localhost:8000/api/v1"
```

### 2. Create two accounts

`account_id` is a **server-generated** UUID (UUIDv7); you only send the currency.

```bash
curl -s -X POST $API/accounts/ -H "Authorization: Token $TOK" \
     -H "Content-Type: application/json" -d '{"currency":"AED"}'
curl -s -X POST $API/accounts/ -H "Authorization: Token $TOK" \
     -H "Content-Type: application/json" -d '{"currency":"AED"}'
```

**Expect** `201` twice, each: `{"data":{"account_id":"<uuid>","currency":"AED","account_type":"USER","status":"ACTIVE"}}`.
Save them:

```bash
export SND="<uuid-first>"
export RCV="<uuid-second>"
```

Quick checks:
- `curl -s -X POST $API/accounts/ -H "Authorization: Token $TOK" -H "Content-Type: application/json" -d '{"currency":"xyz"}'` -> `422` (unsupported currency).
- Same request without the token -> `401`.

### 3. Fund the sender

There is no public top-up endpoint (out of scope), so fund via the shell (creates a SYSTEM clearing
account and posts a balanced top-up):

```bash
docker compose exec web python manage.py shell -c "
from apps.accounts.models import Account
from apps.ledger.models import LedgerEntry
from apps.ledger.services import post_double_entry
sysacc = (Account.objects.filter(account_type=Account.Type.SYSTEM, currency='AED').first()
          or Account.objects.create(account_type=Account.Type.SYSTEM, currency='AED'))
snd = Account.objects.get(account_id='$SND')
post_double_entry(reference='seed-'+str(snd.account_id), kind=LedgerEntry.Kind.TOPUP, debit_account=sysacc, credit_account=snd, amount_minor=100000)
print('funded', snd.account_id)
"
```

Check the balance:

```bash
curl -s $API/accounts/$SND/balance/ -H "Authorization: Token $TOK"
```
**Expect** `{"data":{"account_id":"<uuid>","balance_minor":100000,"currency":"AED","status":"ACTIVE"}}`.

### 4. Initiate a transfer (async, idempotent)

`Idempotency-Key` is required. Use a fresh key per logical transfer.

```bash
curl -s -X POST $API/transfers/ -H "Authorization: Token $TOK" \
     -H "Content-Type: application/json" -H "Idempotency-Key: key-001" \
     -d "{\"sender_account_id\":\"$SND\",\"receiver_account_id\":\"$RCV\",\"amount_minor\":25000,\"currency\":\"AED\"}"
```
**Expect** `202`: `{"data":{"transfer_id":"<uuid>","status":"PENDING"}}`. Save it:

```bash
export TID="<transfer_id>"
```

### 5. Poll the transfer status

```bash
curl -s $API/transfers/$TID/ -H "Authorization: Token $TOK"
```
**Expect** within ~5s (the relay runs every 5s, then the worker posts): `status` moves `PENDING` ->
`COMPLETED`, and its ledger entries are posted (each references the transfer's `public_id`).

### 6. Verify balances + ledger moved

```bash
curl -s $API/accounts/$SND/balance/ -H "Authorization: Token $TOK"   # balance_minor: 75000
curl -s $API/accounts/$RCV/balance/ -H "Authorization: Token $TOK"   # balance_minor: 25000
curl -s $API/accounts/$SND/ledger/  -H "Authorization: Token $TOK"   # items: TOPUP credit + TRANSFER debit
```
**Expect** sender `75000`, receiver `25000`. The ledger lists each entry with `direction`,
`amount_minor`, `balance_after`, `reference`, `created_at`. (Paginate with `?cursor=<next_cursor>`.)

---

## 7. Scenario checks (the interesting bits)

### Idempotency - replay (same key, same body)
```bash
curl -si -X POST $API/transfers/ -H "Authorization: Token $TOK" \
     -H "Content-Type: application/json" -H "Idempotency-Key: key-001" \
     -d "{\"sender_account_id\":\"$SND\",\"receiver_account_id\":\"$RCV\",\"amount_minor\":25000,\"currency\":\"AED\"}" | head -1
```
**Expect** `200` (not `202`) and the **same** `transfer_id` as step 4 - no second transfer. (Redis-backed,
48h TTL.)

### Idempotency - conflict (same key, different body)
```bash
curl -s -X POST $API/transfers/ -H "Authorization: Token $TOK" \
     -H "Content-Type: application/json" -H "Idempotency-Key: key-001" \
     -d "{\"sender_account_id\":\"$SND\",\"receiver_account_id\":\"$RCV\",\"amount_minor\":999,\"currency\":\"AED\"}"
```
**Expect** `409`: `{"error":{"code":"idempotency_key_conflict",...}}` (a reused key must carry the same request).

### Insufficient funds (fails fast, no transfer created)
```bash
curl -s -X POST $API/transfers/ -H "Authorization: Token $TOK" \
     -H "Content-Type: application/json" -H "Idempotency-Key: key-broke" \
     -d "{\"sender_account_id\":\"$SND\",\"receiver_account_id\":\"$RCV\",\"amount_minor\":9999999,\"currency\":\"AED\"}"
```
**Expect** `422`: `{"error":{"code":"insufficient_funds",...}}`.

### Authorization (can't send from an account you don't own)
Create a second user + token, then try to send from `$SND` (owned by user 1):
```bash
docker compose exec web python manage.py createsuperuser   # e.g. user2
docker compose exec web python manage.py drf_create_token user2   # export TOK2=...
curl -s -X POST $API/transfers/ -H "Authorization: Token $TOK2" \
     -H "Content-Type: application/json" -H "Idempotency-Key: key-evil" \
     -d "{\"sender_account_id\":\"$SND\",\"receiver_account_id\":\"$RCV\",\"amount_minor\":100,\"currency\":\"AED\"}"
```
**Expect** `403`: `{"error":{"code":"forbidden",...}}` (the check lives in the service).

### Rate limit
Fire the money endpoint rapidly (dev limit is 15/min per user):
```bash
for i in $(seq 1 20); do
  curl -s -o /dev/null -w "%{http_code} " -X POST $API/transfers/ -H "Authorization: Token $TOK" \
       -H "Content-Type: application/json" -H "Idempotency-Key: rl-$i" \
       -d "{\"sender_account_id\":\"$SND\",\"receiver_account_id\":\"$RCV\",\"amount_minor\":1,\"currency\":\"AED\"}"
done; echo
```
**Expect** a run of `202`/`200`, then `429` once the per-minute limit trips.

### Reconciliation (ledger integrity)
```bash
docker compose exec web python manage.py reconcile
```
**Expect** `reconciliation OK - all rules hold` (exit 0). It checks per-account balance
consistency, per-transaction zero-sum, system-wide zero-sum per currency, and no negative USER balance.

---

## 8. Observe it

- **Flower** (Celery jobs/queues/workers): http://localhost:5555 - watch `process_transfer_task` fire.
- **Django admin** (browse rows): http://localhost:8000/admin/ (log in with your superuser). Open a
  Transfer to see its ledger entries + emitted events; the ledger is view-only (append-only).
- **Structured logs** with a correlation id that spans API + worker:
  ```bash
  docker compose logs worker-transfers --tail 20      # look for cid=<transfer_id> ... transfer completed
  ```
- **Crash recovery / dead-letter**: easiest via the playground ("Sweeper recovery"), which creates a
  stuck `PROCESSING` transfer and recovers it.

---

## Results checklist

- [ ] `POST /accounts` -> 201 with a server-generated UUID `account_id`; bad currency -> 422; no token -> 401
- [ ] `POST /transfers` -> 202 PENDING; polls to COMPLETED; balances + ledger move correctly
- [ ] Same key + same body -> 200 replay (same id); different body -> 409
- [ ] Over-balance -> 422 insufficient_funds (no transfer created)
- [ ] Send from an unowned account -> 403 forbidden
- [ ] Rapid fire -> 429 rate_limited
- [ ] `manage.py reconcile` -> OK
- [ ] Playground: all 7 scenarios behave as tabled above
