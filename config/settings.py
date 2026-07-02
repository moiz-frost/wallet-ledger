"""Django settings - single env-driven module (12-factor), no dev/prod/test split."""

from pathlib import Path

import environ
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(
    DEBUG=(bool, False),
    ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1"]),
)
# Load a local .env if present (never committed; see .env.example).
environ.Env.read_env(BASE_DIR / ".env")

# --- Core ---------------------------------------------------------------------
SECRET_KEY = env("SECRET_KEY", default="dev-insecure-change-me")
DEBUG = env("DEBUG")
ALLOWED_HOSTS = env("ALLOWED_HOSTS")

# Fail closed: never run in production on the insecure dev key.
if not DEBUG and SECRET_KEY == "dev-insecure-change-me":
    raise ImproperlyConfigured("SECRET_KEY must be set to a strong value when DEBUG is off.")

# Production hardening (DEBUG=False). Assumes TLS is terminated upstream (proxy/LB) that sets
# X-Forwarded-Proto; local HTTP dev (DEBUG=True) is unaffected.
if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    CSRF_COOKIE_SAMESITE = "Lax"
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])

# --- Applications -------------------------------------------------------------
DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "whitenoise.runserver_nostatic",  # precede staticfiles: WhiteNoise serves static in dev too
    "django.contrib.staticfiles",
]
THIRD_PARTY_APPS = [
    "rest_framework",
    "rest_framework.authtoken",
    "drf_spectacular",
]
LOCAL_APPS = [
    "apps.common",
    "apps.accounts",
    "apps.ledger",
    "apps.transfers",
    "apps.events",
    "apps.playground",  # DEBUG-only interactive tester (views 404 when DEBUG=False)
]
INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "apps.common.middleware.CorrelationIdMiddleware",  # bind a request id before anything logs
    "whitenoise.middleware.WhiteNoiseMiddleware",  # serve static under gunicorn (no proxy needed)
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# --- Database (Postgres only; DATABASE_URL is the single source) --------------
# e.g. postgres://USER:PASS@HOST:PORT/NAME  (compose default points at the `db` service)
DATABASES = {
    "default": env.db(
        "DATABASE_URL",
        default="postgres://wallet:wallet@localhost:5432/wallet_ledger",
    ),
}

# --- Auth ---------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# --- I18N / TZ ----------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# --- Static -------------------------------------------------------------------
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    # WhiteNoise: compressed + hashed filenames for cache-busting (requires collectstatic).
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Django REST Framework ----------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.TokenAuthentication",
    ]
    # SessionAuthentication (for the browsable API) only while DEBUG.
    + (["rest_framework.authentication.SessionAuthentication"] if DEBUG else []),
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_RENDERER_CLASSES": [
        "apps.common.renderers.EnvelopeJSONRenderer",
    ]
    + (["rest_framework.renderers.BrowsableAPIRenderer"] if DEBUG else []),
    # Standard {data}/{error} envelope: success wrapped by the renderer above,
    # errors shaped by this handler (AGENTS.md §15).
    "EXCEPTION_HANDLER": "apps.common.exceptions.exception_handler",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "transfers": env("TRANSFERS_THROTTLE_RATE", default="60/min"),  # tight scope on the money endpoint
        "anon": env("ANON_THROTTLE_RATE", default="30/min"),   # baseline on unauthenticated requests
        "user": env("USER_THROTTLE_RATE", default="240/min"),  # baseline on authenticated reads
    },
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Wallet & Ledger API",
    "DESCRIPTION": "Event-driven wallet with a double-entry ledger.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
}

# --- Cache (rate-limit state; a separate Redis DB from the Celery broker) ------
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": env("CACHE_URL", default="redis://localhost:6379/1"),
    }
}

# --- Logging (structured logging is a planned build task; basic console for now)
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "correlation_id": {"()": "apps.common.observability.CorrelationIdFilter"},
    },
    "formatters": {
        "structured": {
            "format": "level=%(levelname)s logger=%(name)s cid=%(correlation_id)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "filters": ["correlation_id"],
            "formatter": "structured",
        },
    },
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO")},
}

# --- Celery / Redis (async money processing; the DB is the source of truth) ----
CELERY_BROKER_URL = env("REDIS_URL", default="redis://localhost:6379/0")
CELERY_TASK_IGNORE_RESULT = True           # no result backend - all state lives in the DB
CELERY_WORKER_HIJACK_ROOT_LOGGER = False    # keep Django LOGGING (structured + correlation id) in the worker
CELERY_WORKER_SEND_TASK_EVENTS = True       # emit task events so Flower can observe the pipeline live
CELERY_TASK_SEND_SENT_EVENT = True
OUTBOX_MAX_ATTEMPTS = env.int("OUTBOX_MAX_ATTEMPTS", default=10)  # relay give-up → dead-letter
CELERY_TASK_ACKS_LATE = True               # ack only after the task returns → redelivery on crash
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1      # one transfer at a time per worker process
CELERY_TASK_DEFAULT_QUEUE = "default"
# Transfers get a dedicated queue (the money hot-path) so they are processed ASAP and are never
# stuck behind maintenance tasks (relay/sweeper) on the default queue. Run a dedicated worker for it.
CELERY_TASK_ROUTES = {"apps.transfers.tasks.process_transfer_task": {"queue": "transfers"}}
CELERY_BROKER_TRANSPORT_OPTIONS = {"visibility_timeout": 3600}  # unacked-task redelivery window
CELERY_TIMEZONE = "UTC"
CELERY_BEAT_SCHEDULE = {
    "relay-outbox": {"task": "apps.events.tasks.relay_outbox", "schedule": 5.0},
    "sweep-stuck-transfers": {"task": "apps.transfers.tasks.sweep_stuck_transfers", "schedule": 60.0},
    "reconcile-ledger": {"task": "apps.ledger.tasks.reconcile_task", "schedule": 300.0},
}
