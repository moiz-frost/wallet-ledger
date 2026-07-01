from django.contrib import admin

from apps.accounts.models import Account


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ("account_id", "account_type", "owner", "currency", "status", "created_at")
    list_filter = ("account_type", "status", "currency")
    search_fields = ("account_id", "id")
    readonly_fields = ("id", "created_at", "updated_at")
