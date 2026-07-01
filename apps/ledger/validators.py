"""Ledger posting validators — pure functions, raise RuleViolationError."""

from apps.common.exceptions import RuleViolationError


def check_amount_positive(amount_minor):
    """A posting always moves a positive whole number of minor units."""
    # `type() is int` (not isinstance) so bool — a subclass of int — is rejected too.
    if type(amount_minor) is not int or amount_minor <= 0:
        raise RuleViolationError("amount_minor must be a positive integer number of minor units.")
