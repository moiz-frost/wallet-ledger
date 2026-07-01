# syntax=docker/dockerfile:1

# --- builder: install runtime dependencies into an isolated venv ---------------
FROM python:3.14-slim AS builder
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN python -m venv /venv
ENV PATH="/venv/bin:$PATH"
# Dependencies change less often than code → copy + install first for layer caching.
COPY requirements.txt .
RUN pip install -r requirements.txt

# --- base: venv + app + non-root user (shared by dev and runtime) --------------
FROM python:3.14-slim AS base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/venv/bin:$PATH"
RUN useradd --create-home --uid 1000 app
WORKDIR /app
COPY --from=builder /venv /venv
COPY --chown=app:app . /app
# WORKDIR created /app as root; make it (and STATIC_ROOT) writable by the non-root user
# so build/startup collectstatic can write there without a bind mount.
RUN mkdir -p /app/staticfiles && chown app:app /app /app/staticfiles
USER app
EXPOSE 8000

# --- dev: base + test/dev deps (opt-in `--target dev`; docker-compose builds this) ---
FROM base AS dev
USER root
RUN pip install -r requirements-dev.txt
USER app

# --- runtime: production image AND default build target (kept LAST) ------------
FROM base AS runtime
# Collect static at BUILD (served by WhiteNoise) so boot is fast and a static failure fails
# the build, not startup. Dummy env just lets settings import; collectstatic touches no DB.
RUN SECRET_KEY=build DEBUG=True python manage.py collectstatic --noinput
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz').status==200 else 1)"
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3"]
