import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

app = Celery("wallet_ledger")
# All CELERY_* settings live in Django settings (single source of config).
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
