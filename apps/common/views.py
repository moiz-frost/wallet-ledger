from django.db import connection
from django.http import JsonResponse


def healthz(request):
    """Liveness/readiness probe: confirms the app boots and Postgres is reachable.

    Intentionally unauthenticated and dependency-light so it can back a container
    healthcheck / load-balancer probe.
    """
    db_ok = True
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        db_ok = False
    return JsonResponse(
        {"status": "ok" if db_ok else "degraded", "database": db_ok},
        status=200 if db_ok else 503,
    )
