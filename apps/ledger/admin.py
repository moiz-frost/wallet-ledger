from django.contrib import admin

from apps.ledger.models import LedgerEntry, ReconciliationRun


@admin.register(LedgerEntry)
class LedgerEntryAdmin(admin.ModelAdmin):
    """View-only: the ledger is append-only, so no add/change/delete from admin."""

    list_display = ("id", "created_at", "reference", "transfer", "account",
                    "direction", "amount_minor", "balance_after", "kind")
    list_filter = ("direction", "kind", "currency")
    search_fields = ("reference", "account__account_id")
    ordering = ("-id",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ReconciliationRun)
class ReconciliationRunAdmin(admin.ModelAdmin):
    """View-only audit trail: one row per reconciliation pass (scheduled or manual)."""

    list_display = ("id", "created_at", "ok", "violation_count")
    list_filter = ("ok",)
    readonly_fields = ("created_at", "ok", "violation_count", "violations")
    ordering = ("-id",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
