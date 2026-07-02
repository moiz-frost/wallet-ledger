from django.contrib import admin
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from apps.events.models import OutboxEvent
from apps.ledger.models import LedgerEntry
from apps.transfers.models import Transfer


@admin.register(Transfer)
class TransferAdmin(admin.ModelAdmin):
    """View-only. The detail page drills into this transfer's ledger entries and emitted events."""

    list_display = ("id", "public_id", "status", "kind", "sender", "receiver", "amount_minor",
                    "currency", "attempts", "failure_reason", "created_at", "completed_at")
    list_filter = ("status", "kind", "currency")
    search_fields = ("public_id", "sender__account_id", "receiver__account_id")
    ordering = ("-created_at",)
    readonly_fields = ("ledger_entries", "events")

    @admin.display(description="Ledger entries (reference = transfer public_id)")
    def ledger_entries(self, obj):
        rows = LedgerEntry.objects.filter(transfer=obj).select_related("account").order_by("id")
        if not rows:
            return "- none posted -"
        body = format_html_join(
            "",
            "<tr><td>{}</td><td>{}</td><td style='text-align:right'>{}</td>"
            "<td style='text-align:right'>{}</td><td>{}</td></tr>",
            ((e.direction, e.account.account_id, e.amount_minor, e.balance_after, e.reference)
             for e in rows),
        )
        return format_html(
            "<table><tr><th>direction</th><th>account</th><th>amount</th>"
            "<th>balance_after</th><th>reference</th></tr>{}</table>", body)

    @admin.display(description="Events (outbox, aggregate_id = transfer public_id)")
    def events(self, obj):
        rows = OutboxEvent.objects.filter(aggregate_id=str(obj.public_id)).order_by("id")
        if not rows:
            return "- none -"
        return format_html_join(
            mark_safe("<br>"), "{} [{}] @ {}",
            ((e.event_type, e.status, e.created_at.isoformat()) for e in rows))

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
