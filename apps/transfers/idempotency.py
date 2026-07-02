"""Redis-backed transfer idempotency (48h TTL) - replaces the DB unique on (sender, key).

Trade-off: Redis is the sole dedup store now, so it MUST run with AOF persistence in production.
If it loses a key inside the window a retry can create a second transfer (double-spend); the DB unique
that used to prevent that is gone by design (see DESIGN.md). The 48h TTL bounds memory + adds throughput.
"""

import hashlib
import time

from django.core.cache import cache

from apps.common.exceptions import ConflictError

_PREFIX = "idemp:tf:"
_PENDING = "PENDING"
CLAIM_TTL = 60              # a PENDING claim self-heals if the winner crashes mid-create
KEY_TTL = 48 * 60 * 60      # 48h idempotency window
_WAIT_TRIES, _WAIT_DELAY = 40, 0.05   # ≤2s spin so a concurrent duplicate replays instead of erroring


def _key(sender_id, idempotency_key):
    return f"{_PREFIX}{sender_id}:{idempotency_key}"


def fingerprint(receiver_id, amount_minor, currency):
    raw = f"{receiver_id}|{amount_minor}|{currency}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def claim(sender_id, idempotency_key):
    """Atomic SET NX. True if we're the first request for this key; False if it already exists."""
    return cache.add(_key(sender_id, idempotency_key), _PENDING, CLAIM_TTL)


def record(sender_id, idempotency_key, transfer_id, fp):
    """Bind the key to the created transfer for the full window (called after the DB commit)."""
    cache.set(_key(sender_id, idempotency_key), f"{transfer_id}:{fp}", KEY_TTL)


def release(sender_id, idempotency_key):
    """Free the claim so a corrected retry isn't blocked (e.g. after insufficient funds)."""
    cache.delete(_key(sender_id, idempotency_key))


def resolve_existing(sender_id, idempotency_key, fp, transfer_model):
    """The key already existed. Wait briefly for the winner, then replay (200) or 409 on mismatch."""
    key = _key(sender_id, idempotency_key)
    for _ in range(_WAIT_TRIES):
        val = cache.get(key)
        if val and val != _PENDING:
            transfer_id, stored_fp = val.split(":", 1)
            if stored_fp != fp:
                raise ConflictError("Idempotency-Key reused with a different request.",
                                    code="idempotency_key_conflict")
            return transfer_model.objects.get(id=transfer_id), False
        if val is None:  # claim expired before it resolved - safe to retry
            raise ConflictError("Request could not be resolved; retry.", code="idempotency_in_progress")
        time.sleep(_WAIT_DELAY)  # still PENDING - the winner is mid-create
    raise ConflictError("A request with this key is still in progress; retry shortly.",
                        code="idempotency_in_progress")
