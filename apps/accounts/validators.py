"""Account business-rule validators.

Pure, DB-free functions the accounts service calls before persisting. Kept off the model so the
model stays a thin structural definition (AGENTS.md §4 / DESIGN.md §8). They take primitives (not a
model instance), raise RuleViolationError (→ 422), and never touch HTTP or the ORM — so they are
trivially unit-testable without a database.
"""

from apps.accounts.models import Account
from apps.common.exceptions import RuleViolationError


def check_owner_matches_type(*, account_type, owner_id):
    """USER accounts must be owned; SYSTEM (bookkeeping) accounts must not be."""
    if account_type == Account.Type.USER and owner_id is None:
        raise RuleViolationError("USER accounts must have an owner.")
    if account_type == Account.Type.SYSTEM and owner_id is not None:
        raise RuleViolationError("SYSTEM accounts must not have an owner.")
