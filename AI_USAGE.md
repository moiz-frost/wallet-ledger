# AI Usage

This project was built with AI assistance. This document is an honest account of which tools I used,
where they helped, the prompts I gave, and - importantly - what I verified or changed myself. I treated
the AI as a fast pair-programmer working under my direction, not as an authority: every change was
reviewed and verified before it was committed.

## Tools

- **Claude (Anthropic), via Claude Code** - an agentic CLI running the Opus model. Used for
  implementation, refactoring, test writing, documentation, and (via multi-agent review runs) adversarial
  code review.

## How I worked with it (my guardrails)

Two rules I enforced throughout, because they materially changed the output quality:

1. **Plan before code.** I required the exact approach and file-level changes *before* any code was
   written, and I approved or redirected it. (I repeatedly told it: *"give me thought process before
   committing to writing code… stop making changes without verifying with me first."*)
2. **Verify in Docker before every commit.** Nothing was committed until it passed, in the running
   stack: `makemigrations --check` (no drift), the full `pytest` suite, and - for anything on the money
   path - a live end-to-end run (real transfer → ledger entries → events → status).

## Where AI helped

| Area | What the AI did | How I verified |
|---|---|---|
| Scaffolding | Django project + apps, Docker Compose (web/workers/beat/db/redis), Celery+Redis wiring | Booted the stack; hit `/healthz`; confirmed migrations apply |
| Double-entry ledger | `post_double_entry`, derived balance, reconciliation job | Concurrency tests + a property test asserting system-wide zero-sum; a raw-SQL `FOR UPDATE` demo |
| Concurrency & locking | Ascending-id per-row `select_for_update()` lock ordering | Ran N-thread no-double-spend + A→B/B→A deadlock tests on a real DB |
| Idempotency (2 layers) | Client key in Redis (`SET NX`, 48h TTL), ledger-level `UNIQUE(reference,direction)` | Concurrent same-key tests; duplicate-delivery test |
| Async pipeline | Transactional outbox + relay + sweeper; split queues | Live crash/recovery run via the sweeper |
| Dead-letter queue | Outbox `DEAD` cap + replay; poison-task retry cap → terminal FAILED | Unit tests for both paths + drift check |
| API + docs | DRF endpoints, envelope, OpenAPI/Swagger, README, DESIGN, AGENTS | Live requests; Swagger schema validates clean |
| Tooling | `/playground` interactive tester, Django admin, Flower, throttling, structured logging | Ran every scenario live; confirmed DEBUG-gating |
| Review | Multi-agent adversarial reviews (find → refute) of new code | Applied only the findings that survived verification |

## Representative prompts I gave

The collaboration was iterative and correction-heavy. A representative selection (verbatim):

- *"implementing business rules on the model is not the correct way. we should separate these checks and
  move them independently and keep our models thin. what do you suggest? and update the docs."*
- *"Currency mismatch - no need for this check. we are always gonna do same currency transfers for now.
  only check this before transfering in sync."*
- *"we decided on uuid7, why are we still using uuid4?"*
- *"Problem 2 … Bruh this can be solved with idempotency simply."* (drove the switch to ledger-level
  idempotency instead of a transfer-row lock)
- *"remove all such comments … code should be self documented. also just replace it with a one or two
  lines not the elaborate guide."*
- *"do a deep review of the current codebase and if all is good update the agents and design with
  accurate info in regards to the architecture including lock ordering."*
- *"show me step by step where every piece of code touches from when the user initiates a transaction
  till execution, outbox and inbox … what celery is and how it works with redis."* (I made it explain
  the design until I was satisfied it - and I - understood it)
- *"i need an api interface to play around with the application and test it out."*
- *"we forgot dead letter queue."*

## What I verified, changed, or corrected

The AI's first attempts were often not what I wanted. Things I caught and had it change:

- **Thin models.** It initially put business rules on the models; I had it move row-local rules into
  pure validators and stateful rules into the service layer.
- **Removed an unnecessary check.** I removed the currency check from the posting service (it belongs as
  a synchronous pre-check before enqueue, not on every posting).
- **UUID consistency.** Caught leftover `uuid4` usage after we'd standardized on time-ordered `uuid7`.
- **Idempotency redesign.** Pushed it from a transfer-row lock to ledger-level
  `UNIQUE(reference, direction)` for exactly-once posting.
- **Comment/commit style.** Cut verbose "tutorial" comments; kept code self-documenting and commits
  short.
- **Dead-letter queue.** Noticed it was described in the design but not implemented, and had both the
  outbox and poison-task paths built.
- **Security hardening from review.** An adversarial review pass I ran flagged that the dev server and
  Flower were published on `0.0.0.0` (LAN-reachable on a DEBUG stack) and that a dev endpoint's
  decorator order returned 405 instead of 404 in prod - both fixed.
- **Every commit** was gated on a green `pytest` run and (for money-path changes) a live Docker run; I
  did not accept "it should work."

## My own judgment (not the AI's)

The load-bearing decisions were mine, with the AI arguing trade-offs on request: the single-domain
monolith over microservices, strong consistency over throughput, derived balance over a cached column,
reversal as a separate transfer, the scope cuts (topup/reverse designed but not built), and the
engineering conventions (thin models, service layer, minimal DB constraints, concise docs).
