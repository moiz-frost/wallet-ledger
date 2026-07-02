import logging

from celery import shared_task

from apps.ledger.reconciliation import reconcile

logger = logging.getLogger(__name__)


@shared_task
def reconcile_task():
    """Periodic ledger reconciliation - logs any consistency violations, never auto-mutates."""
    violations = reconcile()
    if violations:
        logger.error("reconciliation found %d violation(s): %s", len(violations), violations)
    return len(violations)
