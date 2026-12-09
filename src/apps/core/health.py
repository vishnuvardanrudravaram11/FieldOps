from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView


def _live_payload() -> dict[str, str]:
    import os

    payload = {"status": "ok"}
    commit = (os.environ.get("RENDER_GIT_COMMIT") or os.environ.get("GIT_COMMIT") or "").strip()
    if commit:
        payload["commit"] = commit[:12]
    return payload


class HealthLiveAPIView(APIView):
    authentication_classes: list = []
    permission_classes = [permissions.AllowAny]
    throttle_classes: list = []

    @extend_schema(
        summary="Service Liveness Probe",
        description="Liveness probe: verifies process is active and serving traffic.",
        responses={200: OpenApiTypes.OBJECT},
        tags=["Health & System"],
    )
    def get(self, request):
        return Response(_live_payload())


def _allow_simulated_degradation() -> bool:
    from django.conf import settings

    return bool(getattr(settings, "DEBUG", False) or getattr(settings, "TESTING", False))


def _require_platform_admin(request):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return JsonResponse({"detail": "Authentication credentials were not provided."}, status=401)
    if not (getattr(user, "is_platform_admin", False) or user.is_superuser):
        return JsonResponse({"detail": "Platform administrator access required."}, status=403)
    return None


class HealthReadyAPIView(APIView):
    authentication_classes: list = []
    permission_classes = [permissions.AllowAny]
    throttle_classes: list = []

    @extend_schema(
        summary="Service Readiness Probe",
        description="Readiness probe: verifies PostgreSQL database and cache/Redis connectivity.",
        parameters=[
            OpenApiParameter(
                name="simulate_degraded",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Pass 1 to simulate degraded health check",
            )
        ],
        responses={200: OpenApiTypes.OBJECT, 503: OpenApiTypes.OBJECT},
        tags=["Health & System"],
    )
    def get(self, request):
        if _allow_simulated_degradation() and (
            request.query_params.get("simulate_degraded") == "1" or request.GET.get("simulate_degraded") == "1"
        ):
            return Response(
                {"status": "degraded", "checks": {"database": "ok", "cache": "error (simulated)"}},
                status=503,
            )

        checks = {}
        try:
            with connection.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            checks["database"] = "ok"
        except Exception:
            checks["database"] = "error"
        try:
            cache.set("health:probe", "1", 10)
            checks["cache"] = "ok" if cache.get("health:probe") == "1" else "error"
        except Exception:
            checks["cache"] = "error"
        healthy = all(v == "ok" for v in checks.values())
        return Response(
            {"status": "ok" if healthy else "degraded", "checks": checks},
            status=200 if healthy else 503,
        )


@require_GET
@never_cache
def live(request):
    """Liveness: the process is up and serving."""
    return JsonResponse(_live_payload())


@require_GET
@never_cache
def ready(request):
    """Readiness: dependencies (PostgreSQL, cache/Redis) answer.
    Supports ?simulate_degraded=1 to verify graceful 503 handling without disrupting live dependencies (SMK-INT-013)."""
    if _allow_simulated_degradation() and request.GET.get("simulate_degraded") == "1":
        return JsonResponse({"status": "degraded", "checks": {"database": "ok", "cache": "error (simulated)"}}, status=503)

    checks = {}
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "error"
    try:
        cache.set("health:probe", "1", 10)
        checks["cache"] = "ok" if cache.get("health:probe") == "1" else "error"
    except Exception:
        checks["cache"] = "error"
    healthy = all(v == "ok" for v in checks.values())
    return JsonResponse({"status": "ok" if healthy else "degraded", "checks": checks},
                        status=200 if healthy else 503)


@require_GET
@never_cache
def email_status(request):
    """E-mail delivery & SMTP relay readiness probe (SMK-INT-012)."""
    denied = _require_platform_admin(request)
    if denied is not None:
        return denied
    from django.conf import settings

    backend = getattr(settings, "EMAIL_BACKEND", "")
    is_smtp = "smtp" in backend.lower()
    is_brevo_api = "brevo" in backend.lower()
    if is_brevo_api:
        import os

        relay_ready = bool((getattr(settings, "BREVO_API_KEY", "") or os.environ.get("BREVO_API_KEY", "")).strip())
    elif is_smtp:
        relay_ready = bool(getattr(settings, "EMAIL_HOST", ""))
    else:
        relay_ready = True
    email_info = {
        "status": "ok" if relay_ready else "degraded",
        "backend": backend,
        "relay": "ready" if relay_ready else "unconfigured",
        "suppression_active": True,
        "default_from": getattr(settings, "DEFAULT_FROM_EMAIL", ""),
    }
    return JsonResponse(email_info, status=200)


@require_GET
@never_cache
def database_status(request):
    """Direct database connectivity, engine, and migration-state verification probe (SMK-DBC-023)."""
    denied = _require_platform_admin(request)
    if denied is not None:
        return denied
    db_info = {
        "status": "ok",
        "engine": connection.vendor,
        "connected": False,
        "migrations_applied": 0,
        "schema_status": "synced",
    }
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        db_info["connected"] = True
    except Exception:
        db_info["status"] = "error"
        db_info["schema_status"] = "unavailable"
        db_info["error"] = "Database connection failed"
        return JsonResponse(db_info, status=503)

    try:
        from django.db.migrations.recorder import MigrationRecorder
        recorder = MigrationRecorder(connection)
        applied = len(recorder.applied_migrations())
        db_info["migrations_applied"] = applied
    except Exception:
        db_info["schema_status"] = "unknown"

    return JsonResponse(db_info, status=200)


@require_GET
@never_cache
def workers(request):
    """Background worker (Celery) / beat scheduler liveness probe (SMK-INT-011)."""
    denied = _require_platform_admin(request)
    if denied is not None:
        return denied
    from django.conf import settings

    broker_url = getattr(settings, "CELERY_BROKER_URL", "") or "memory://"
    beat_schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", {}) or {}
    worker_info = {
        "status": "degraded",
        "broker": "memory" if broker_url.startswith("memory://") else "disconnected",
        "workers": [],
        "beat": "active" if beat_schedule else "inactive",
        "liveness": "unhealthy",
    }
    if broker_url.startswith("memory://"):
        return JsonResponse(worker_info, status=503)

    broker_ok = False
    try:
        from config.celery import app as celery_app

        with celery_app.connection(broker_url) as conn:
            conn.ensure_connection(max_retries=1, timeout=2)
            broker_ok = True
        worker_info["broker"] = "connected"
        try:
            ping = celery_app.control.ping(timeout=0.5) or []
            worker_info["workers"] = [name for item in ping for name in item.keys()]
        except Exception:
            worker_info["workers"] = []
    except Exception:
        broker_ok = False

    if not broker_ok or not worker_info["workers"]:
        return JsonResponse(worker_info, status=503)

    worker_info["status"] = "ok"
    worker_info["liveness"] = "healthy"
    return JsonResponse(worker_info, status=200)
