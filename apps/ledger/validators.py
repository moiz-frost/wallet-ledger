"""Ledger posting validators.

Pure, DB-free functions the posting service calls before writing entries. Row-local invariants
only; stateful rules (no-overdraft, which needs the account row lock; currency match, which is
cross-model) live in the posting service. They raise RuleViolationError (→ 422) and never touch
HTTP or the ORM. See AGENTS.md §4 / DESIGN.md §8.
"""

from apps.common.exceptions import RuleViolationError


def check_amount_positive(amount_minor):
    """A posting always moves a positive whole number of minor units."""
    # `type() is int` (not isinstance) so bool — a subclass of int — is rejected too.
    if type(amount_minor) is not int or amount_minor <= 0:
        raise RuleViolationError("amount_minor must be a positive integer number of minor units.")
