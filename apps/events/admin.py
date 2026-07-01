from django.contrib import admin

from apps.events.models import OutboxEvent


@admin.register(OutboxEvent)
class OutboxEventAdmin(admin.ModelAdmin):
    list_display = ("id", "event_type", "aggregate_id", "status", "attempts", "created_at", "published_at")
    list_filter = ("status", "event_type")
    search_fields = ("aggregate_id", "event_id")
    ordering = ("-id",)
    readonly_fields = ("event_id", "created_at", "published_at")


# InboxEvent has a composite PK (scaffolding, no rows yet) — Django admin support for composite
# PKs is limited, so it is intentionally not registered here.
