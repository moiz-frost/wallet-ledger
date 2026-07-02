import uuid

from django.db import models
from django.utils import timezone


class OutboxEvent(models.Model):
    """Transactional outbox: an event written in the same txn as the state change, published by the relay."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        PUBLISHED = "PUBLISHED", "Published"
        FAILED = "FAILED", "Failed"
        DEAD = "DEAD", "Dead"  # relay gave up after OUTBOX_MAX_ATTEMPTS → dead-letter, alert + manual replay

    id = models.BigAutoField(primary_key=True)
    event_id = models.UUIDField(default=uuid.uuid7, editable=False, db_index=True)
    event_type = models.CharField(max_length=64)
    aggregate_type = models.CharField(max_length=32, default="transfer")  # what aggregate_id refers to
    aggregate_id = models.CharField(max_length=64, db_index=True)  # the aggregate's public id
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveIntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "outbox_events"
        indexes = [models.Index(fields=["status", "available_at"], name="outbox_relay_scan")]

    def __str__(self):
        return f"{self.event_type} [{self.status}] agg={self.aggregate_id}"
