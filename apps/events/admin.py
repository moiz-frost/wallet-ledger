from django.contrib import admin
from django.utils import timezone

from apps.events.models import OutboxEvent


@admin.action(description="Replay selected dead events (→ PENDING)")
def replay_dead(modeladmin, request, queryset):
    n = queryset.filter(status=OutboxEvent.Status.DEAD).update(
        status=OutboxEvent.Status.PENDING, available_at=timezone.now(), attempts=0)
    modeladmin.message_user(request, f"replayed {n} dead event(s)")


@admin.register(OutboxEvent)
class OutboxEventAdmin(admin.ModelAdmin):
    list_display = ("id", "event_type", "aggregate_id", "status", "attempts", "created_at", "published_at")
    list_filter = ("status", "event_type")
    search_fields = ("aggregate_id", "event_id")
    ordering = ("-id",)
    readonly_fields = ("event_id", "created_at", "published_at")
    actions = [replay_dead]


# InboxEvent has a composite PK (scaffolding, no rows yet) - Django admin support for composite
# PKs is limited, so it is intentionally not registered here.
