import uuid

from django.conf import settings
from django.db import models


class Account(models.Model):
    """A money-holding account: a customer wallet (USER) or a bookkeeping account (SYSTEM).

    The model is intentionally thin — structure only. Business rules (USER↔owner pairing,
    unique account_id, currency match) live in apps/accounts/validators.py and the accounts
    service, not on the model and not in DB constraints — see AGENTS.md §4 / DESIGN.md §8.
    """

    class Type(models.TextChoices):
        USER = "USER", "User"
        SYSTEM = "SYSTEM", "System"

    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        FROZEN = "FROZEN", "Frozen"
        CLOSED = "CLOSED", "Closed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid7, editable=False)
    account_id = models.CharField(max_length=64, db_index=True)  # public id; uniqueness enforced in app
    account_type = models.CharField(max_length=8, choices=Type.choices, default=Type.USER)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="accounts",
        db_constraint=False,  # referential integrity enforced in the app, not the DB
    )
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "accounts"

    def __str__(self):
        return f"{self.account_id} ({self.account_type}/{self.currency})"
