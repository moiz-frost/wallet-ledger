import uuid

from django.db import models
from django.utils import timezone


class OutboxEvent(models.Model):
    """Transactional outbox: an event written in the SAME txn as the state change, published later
    by the relay (which flips PENDING → PUBLISHED). `available_at` + `attempts` drive retry/backoff.
    """

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        PUBLISHED = "PUBLISHED", "Published"
        FAILED = "FAILED", "Failed"

    id = models.BigAutoField(primary_key=True)
    event_id = models.UUIDField(default=uuid.uuid7, editable=False, db_index=True)
    event_type = models.CharField(max_length=64)
    aggregate_id = models.CharField(max_length=64, db_index=True)  # e.g. the transfer id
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


class InboxEvent(models.Model):
    """Consumer dedup/ack: a row means `consumer` has processed `event_id`, so redeliveries are
    skipped. Composite PK (event_id, consumer) lets independent consumers dedup the same event.
    """

    pk = models.CompositePrimaryKey("event_id", "consumer")
    event_id = models.UUIDField()
    consumer = models.CharField(max_length=64)
    processed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inbox_events"

    def save(self, *args, **kwargs):
        # Insert-only dedup record: force INSERT so a redelivery deterministically hits the
        # composite-PK violation (a plain .save() would otherwise UPDATE-first and misbehave).
        kwargs.setdefault("force_insert", True)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.consumer} <- {self.event_id}"
