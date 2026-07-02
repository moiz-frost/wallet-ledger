import logging

from celery import shared_task

from apps.ledger.models import ReconciliationRun
from apps.ledger.reconciliation import reconcile

logger = logging.getLogger(__name__)


@shared_task
def reconcile_task():
    """Periodic ledger reconciliation - persists a ReconciliationRun audit record and logs any
    violations. Never auto-mutates the ledger."""
    violations = reconcile()
    ReconciliationRun.record(violations)  # durable audit trail (every run, ok or not)
    if violations:
        logger.error("reconciliation found %d violation(s): %s", len(violations), violations)
    return len(violations)
