# AI Usage

I built this project with AI assistance. This is an account of which tools I used, where they helped, the prompts I gave, and what I verified or changed myself. I used the AI as a fast pair-programmer under my direction. I reviewed and verified every change before committing it.

## Tools

Claude (Anthropic) via Claude Code, an agentic CLI running the Opus model. Used for implementation, refactoring, tests, documentation, and adversarial code review via multi-agent runs.

## My guardrails

Two rules I enforced throughout:

1. Plan before code. I required the approach and file-level changes before any code was written, then approved or redirected. ("give me thought process before committing to writing code… stop making changes without verifying with me first.")
2. Verify in Docker before every commit. Nothing was committed until it passed in the running stack: `makemigrations --check` (no drift), the full `pytest` suite, and for anything on the money path a live end-to-end run (real transfer to ledger entries to events to status).

## Where AI helped

| Area | What the AI did | How I verified |
|---|---|---|
| Scaffolding | Django project + apps, Docker Compose (web/workers/beat/db/redis), Celery+Redis wiring | Booted the stack; hit `/healthz`; confirmed migrations apply |
| Double-entry ledger | `post_double_entry`, derived balance, reconciliation job | Concurrency tests + a property test asserting system-wide zero-sum; a raw-SQL `FOR UPDATE` demo |
| Concurrency & locking | Ascending-id per-row `select_for_update()` lock ordering | N-thread no-double-spend + A→B/B→A deadlock tests on a real DB |
| Idempotency (2 layers) | Client key in Redis (`SET NX`, 48h TTL), ledger-level `UNIQUE(reference,direction)` | Concurrent same-key tests; duplicate-delivery test |
| Async pipeline | Transactional outbox + relay + sweeper; split queues | Live crash/recovery run via the sweeper |
| Dead-letter queue | Outbox `DEAD` cap + replay; poison-task retry cap to terminal FAILED | Unit tests for both paths + drift check |
| API + docs | DRF endpoints, envelope, OpenAPI/Swagger, README, DESIGN, AGENTS | Live requests; Swagger schema validates clean |
| Tooling | `/playground` interactive tester, Django admin, Flower, throttling, structured logging | Ran every scenario live; confirmed DEBUG-gating |
| Review | Multi-agent adversarial reviews (find then refute) of new code | Applied only the findings that survived verification |

## Representative prompts I gave

The work was iterative and correction-heavy. A verbatim selection:

- *"implementing business rules on the model is not the correct way. we should separate these checks and
  move them independently and keep our models thin. what do you suggest? and update the docs."*
- *"Currency mismatch, no need for this check. we are always gonna do same currency transfers for now.
  only check this before transfering in sync."*
- *"we decided on uuid7, why are we still using uuid4?"*
- *"Problem 2 … Bruh this can be solved with idempotency simply."* (drove the switch to ledger-level
  idempotency instead of a transfer-row lock)
- *"remove all such comments … code should be self documented. also just replace it with a one or two
  lines not the elaborate guide."*
- *"do a deep review of the current codebase and if all is good update the agents and design with
  accurate info in regards to the architecture including lock ordering."*
- *"show me step by step where every piece of code touches from when the user initiates a transaction
  till execution, outbox and inbox … what celery is and how it works with redis."*
- *"i need an api interface to play around with the application and test it out."*
- *"we forgot dead letter queue."*

## What I verified, changed, or corrected

The AI's first attempts often were not what I wanted. Things I caught and had it change:

- Thin models. It initially put business rules on the models. I had it move row-local rules into pure validators and stateful rules into the service layer.
- Removed a currency check from the posting service. It belongs as a synchronous pre-check before enqueue, not on every posting.
- UUID consistency. Caught leftover `uuid4` usage after we standardized on time-ordered `uuid7`.
- Idempotency redesign. Pushed it from a transfer-row lock to ledger-level `UNIQUE(reference, direction)` for exactly-once posting.
- Comment/commit style. Cut verbose tutorial comments; kept code self-documenting and commits short.
- Dead-letter queue. It was described in the design but not implemented. I had both the outbox and poison-task paths built.
- Security hardening from review. An adversarial review pass flagged that the dev server and Flower were published on `0.0.0.0` (LAN-reachable on a DEBUG stack) and that a dev endpoint's decorator order returned 405 instead of 404 in prod. Both fixed.
- Every commit was gated on a green `pytest` run and, for money-path changes, a live Docker run.

## My own judgment (not the AI's)

The load-bearing decisions were mine, with the AI arguing trade-offs on request: the single-domain monolith over microservices, strong consistency over throughput, derived balance over a cached column, reversal as a separate transfer, the scope cuts (topup/reverse designed but not built), and the engineering conventions (thin models, service layer, minimal DB constraints, concise docs).
