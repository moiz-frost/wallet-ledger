import uuid

from django.conf import settings
from django.db import models


class Account(models.Model):
    """A money-holding account: a customer wallet (USER) or bookkeeping account (SYSTEM). Thin."""

    class Type(models.TextChoices):
        USER = "USER", "User"
        SYSTEM = "SYSTEM", "System"

    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        FROZEN = "FROZEN", "Frozen"
        CLOSED = "CLOSED", "Closed"

    id = models.BigAutoField(primary_key=True)  # internal incremental PK
    account_id = models.UUIDField(default=uuid.uuid7, editable=False, unique=True)  # public, server-generated
    account_type = models.CharField(max_length=8, choices=Type.choices, default=Type.USER)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="accounts",
        db_constraint=False,  # FK check is app-level, not a DB constraint -> shard-friendly
    )
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "accounts"

    def __str__(self):
        return f"{self.account_id} ({self.account_type}/{self.currency})"
