"""Redis-backed client idempotency (48h TTL) - the single, standard dedup mechanism for the API.

This dedups client requests (a network retry must not create a second transfer). It is separate from
the ledger's UNIQUE(reference, direction), which is a DB integrity rule that makes the worker's posting
exactly-once. Redis is the sole client-dedup store, so run it with AOF persistence in production.
"""

import hashlib
import time

from django.core.cache import cache

from apps.common.exceptions import ConflictError

_PENDING = "PENDING"
CLAIM_TTL = 60              # a PENDING claim self-heals if the winner crashes mid-create
KEY_TTL = 48 * 60 * 60      # 48h idempotency window
_WAIT_TRIES, _WAIT_DELAY = 40, 0.05   # <=2s spin so a concurrent duplicate replays instead of erroring


def _key(scope, owner_id, idempotency_key):
    return f"idemp:{scope}:{owner_id}:{idempotency_key}"


def fingerprint(*parts):
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def claim(scope, owner_id, idempotency_key):
    """Atomic SET NX. True if we're the first request for this key; False if it already exists."""
    return cache.add(_key(scope, owner_id, idempotency_key), _PENDING, CLAIM_TTL)


def record(scope, owner_id, idempotency_key, object_id, fp):
    """Bind the key to the created object for the full window (called after the DB commit)."""
    cache.set(_key(scope, owner_id, idempotency_key), f"{object_id}:{fp}", KEY_TTL)


def release(scope, owner_id, idempotency_key):
    """Free the claim so a corrected retry isn't blocked (e.g. after insufficient funds)."""
    cache.delete(_key(scope, owner_id, idempotency_key))


def resolve_existing(scope, owner_id, idempotency_key, fp, model):
    """The key already existed. Wait briefly for the winner, then replay (200) or 409 on mismatch."""
    key = _key(scope, owner_id, idempotency_key)
    for _ in range(_WAIT_TRIES):
        val = cache.get(key)
        if val and val != _PENDING:
            object_id, stored_fp = val.split(":", 1)
            if stored_fp != fp:
                raise ConflictError("Idempotency-Key reused with a different request.",
                                    code="idempotency_key_conflict")
            return model.objects.get(id=object_id), False
        if val is None:  # claim expired before it resolved - safe to retry
            raise ConflictError("Request could not be resolved; retry.", code="idempotency_in_progress")
        time.sleep(_WAIT_DELAY)  # still PENDING - the winner is mid-create
    raise ConflictError("A request with this key is still in progress; retry shortly.",
                        code="idempotency_in_progress")
