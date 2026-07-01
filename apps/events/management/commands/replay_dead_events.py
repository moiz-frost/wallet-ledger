from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.events.models import OutboxEvent


class Command(BaseCommand):
    help = "Reset dead-lettered outbox events back to PENDING for redelivery (manual replay)."

    def handle(self, *args, **options):
        n = OutboxEvent.objects.filter(status=OutboxEvent.Status.DEAD).update(
            status=OutboxEvent.Status.PENDING, available_at=timezone.now(), attempts=0)
        self.stdout.write(f"replayed {n} dead event(s)")
