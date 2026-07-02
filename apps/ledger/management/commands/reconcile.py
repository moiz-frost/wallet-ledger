from django.core.management.base import BaseCommand

from apps.ledger.models import ReconciliationRun
from apps.ledger.reconciliation import reconcile


class Command(BaseCommand):
    help = "Check ledger money rules (balances, per-transaction and system-wide zero-sum)."

    def handle(self, *args, **options):
        violations = reconcile()
        ReconciliationRun.record(violations)  # audit trail, same as the scheduled task
        if not violations:
            self.stdout.write(self.style.SUCCESS("reconciliation OK - all rules hold"))
            return
        for v in violations:
            self.stderr.write(self.style.ERROR(v))
        raise SystemExit(1)
