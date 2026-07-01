from django.contrib import admin

from apps.ledger.models import LedgerEntry


@admin.register(LedgerEntry)
class LedgerEntryAdmin(admin.ModelAdmin):
    """View-only: the ledger is append-only, so no add/change/delete from admin."""

    list_display = ("id", "created_at", "reference", "transaction_id", "account",
                    "direction", "amount_minor", "balance_after", "kind")
    list_filter = ("direction", "kind", "currency")
    search_fields = ("reference", "transaction_id", "account__account_id")
    ordering = ("-id",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
