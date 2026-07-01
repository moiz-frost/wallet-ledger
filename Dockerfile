# syntax=docker/dockerfile:1

# --- builder: install dependencies into an isolated venv -----------------------
FROM python:3.14-slim AS builder
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN python -m venv /venv
ENV PATH="/venv/bin:$PATH"
# Dependencies change less often than code → copy + install first for layer caching.
COPY requirements.txt .
RUN pip install -r requirements.txt

# --- runtime: minimal image with only the venv + app ---------------------------
FROM python:3.14-slim AS runtime
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/venv/bin:$PATH"
# Run as a non-root user.
RUN useradd --create-home --uid 1000 app
WORKDIR /app
COPY --from=builder /venv /venv
COPY --chown=app:app . /app
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz').status==200 else 1)"
# Production default: collect static (served by WhiteNoise) then run gunicorn.
# docker-compose overrides this with runserver for the single dev env.
CMD ["sh", "-c", "python manage.py collectstatic --noinput && gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 3"]

# --- dev: production runtime + test/dev deps (docker-compose builds this target) -
FROM runtime AS dev
USER root
RUN pip install -r requirements-dev.txt
USER app
