from django.core.management.base import BaseCommand

from apps.ledger.reconciliation import reconcile


class Command(BaseCommand):
    help = "Check ledger money invariants (balances, per-transaction and system-wide zero-sum)."

    def handle(self, *args, **options):
        violations = reconcile()
        if not violations:
            self.stdout.write(self.style.SUCCESS("reconciliation OK - all invariants hold"))
            return
        for v in violations:
            self.stderr.write(self.style.ERROR(v))
        raise SystemExit(1)
