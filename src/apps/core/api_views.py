import hashlib
import threading
import time
import uuid

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError
from django.http import HttpResponse
from django.utils.cache import patch_vary_headers
from drf_spectacular.utils import extend_schema
from drf_spectacular.views import SCHEMA_KWARGS, SpectacularAPIView
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core.api import StandardPagination
from apps.core.apiutils import ID_PARAM
from apps.core.exceptions import Conflict, NotFound
from apps.core.models import IntegrationEvent, WebhookEndpoint
from apps.core.net import validate_webhook_url
from apps.core.outbox import process_single_event
from apps.tenancy.api import TenantAPIMixin


class IntegrationEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = IntegrationEvent
        fields = [
            "id", "event_type", "aggregate_type", "aggregate_id",
            "payload", "status", "retry_count", "max_retries",
            "error_message", "published_at", "metadata",
            "created_at", "updated_at",
        ]
        read_only_fields = fields


class WebhookEndpointSerializer(serializers.ModelSerializer):
    class Meta:
        model = WebhookEndpoint
        fields = [
            "id", "name", "target_url", "secret_token",
            "event_pattern", "is_active", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]
        extra_kwargs = {
            "secret_token": {"write_only": True, "required": False},
        }

    def validate_target_url(self, value):
        try:
            return validate_webhook_url(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def create(self, validated_data):
        request = self.context.get("request")
        org = getattr(request, "organization", None)
        try:
            return WebhookEndpoint.objects.create(organization=org, **validated_data)
        except IntegrityError as exc:
            raise Conflict("A webhook endpoint with this target URL already exists.", code="duplicate_webhook") from exc

    def update(self, instance, validated_data):
        try:
            return super().update(instance, validated_data)
        except IntegrityError as exc:
            raise Conflict("A webhook endpoint with this target URL already exists.", code="duplicate_webhook") from exc


def _uuid_or_404(pk, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(pk))
    except (ValueError, TypeError) as exc:
        raise NotFound(f"{what} not found.") from exc


@extend_schema(parameters=[ID_PARAM])
class IntegrationEventViewSet(TenantAPIMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = IntegrationEventSerializer
    pagination_class = StandardPagination
    permission_map = {
        "list": "audit.view",
        "retrieve": "audit.view",
        "retry": "organization.update",
    }

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or not getattr(self.request, "organization", None):
            return IntegrationEvent.objects.none()
        qs = IntegrationEvent.objects.for_organization(self.request.organization)
        status_param = self.request.query_params.get("status")
        if status_param:
            qs = qs.filter(status=status_param.upper())
        event_type = self.request.query_params.get("event_type")
        if event_type:
            qs = qs.filter(event_type=event_type)
        return qs

    def get_object(self):
        uid = _uuid_or_404(self.kwargs.get(self.lookup_field), "Integration event")
        obj = self.get_queryset().filter(pk=uid).first()
        if obj is None:
            raise NotFound("Integration event not found.")
        return obj

    @extend_schema(request=None, responses={200: IntegrationEventSerializer})
    @action(detail=True, methods=["post"], url_path="retry")
    def retry(self, request, pk=None):
        event = self.get_object()
        event.status = IntegrationEvent.Status.PENDING
        event.retry_count = 0
        event.save(update_fields=["status", "retry_count", "updated_at"])
        processed = process_single_event(str(event.pk))
        return Response(IntegrationEventSerializer(processed or event).data)


@extend_schema(parameters=[ID_PARAM])
class WebhookEndpointViewSet(
    TenantAPIMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = WebhookEndpointSerializer
    pagination_class = StandardPagination
    permission_map = {
        "list": "audit.view",
        "retrieve": "audit.view",
        "create": "organization.update",
        "partial_update": "organization.update",
        "destroy": "organization.update",
    }

    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or not getattr(self.request, "organization", None):
            return WebhookEndpoint.objects.none()
        qs = WebhookEndpoint.objects.for_organization(self.request.organization)
        is_active = self.request.query_params.get("is_active")
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() in ["true", "1"])
        return qs

    def get_object(self):
        uid = _uuid_or_404(self.kwargs.get(self.lookup_field), "Webhook endpoint")
        obj = self.get_queryset().filter(pk=uid).first()
        if obj is None:
            raise NotFound("Webhook endpoint not found.")
        return obj


_SCHEMA_CACHE_TTL_SECONDS = 3600
_SCHEMA_CACHE_MAX_ENTRIES = 16
_SCHEMA_CACHE_LOCK = threading.Lock()
# Process-local backup cache keeps /api/v1/schema/ fast without waiting on remote cache or Redis outages.
_LOCAL_SCHEMA_CACHE: dict[str, tuple[float, bytes, str, str]] = {}


def clear_cached_schema() -> None:
    """Clear the process-local OpenAPI schema cache (intended for tests)."""
    with _SCHEMA_CACHE_LOCK:
        _LOCAL_SCHEMA_CACHE.clear()


class CachedSpectacularAPIView(SpectacularAPIView):
    """Cache rendered OpenAPI schema responses in Django cache with an outage-safe in-memory fallback."""

    def _schema_cache_key(self, request, renderer) -> str:
        lang = (request.GET.get("lang") or "") if settings.USE_I18N else ""
        version = str(self.api_version or getattr(request, "version", None) or self._get_version_parameter(request) or "")
        urlconf_key = repr(self.urlconf) if self.urlconf is not None else getattr(settings, "ROOT_URLCONF", "")
        parts = (
            type(renderer).__qualname__,
            getattr(renderer, "media_type", ""),
            getattr(renderer, "format", ""),
            lang,
            version,
            urlconf_key,
            str(settings.SPECTACULAR_SETTINGS.get("VERSION", "")),
        )
        digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]
        return f"fieldops:openapi_schema:{digest}"

    @staticmethod
    def _build_cached_http_response(body: bytes, content_type: str, disposition: str) -> HttpResponse:
        resp = HttpResponse(body, content_type=content_type)
        if disposition:
            resp["Content-Disposition"] = disposition
        patch_vary_headers(resp, ("Accept",))
        return resp

    @extend_schema(**SCHEMA_KWARGS)
    def get(self, request, *args, **kwargs):
        if not self.serve_public or self.patterns is not None or self.custom_settings is not None:
            return super().get(request, *args, **kwargs)

        renderer = getattr(request, "accepted_renderer", None)
        if renderer is None:
            renderer, _ = self.perform_content_negotiation(request, force=True)

        cache_key = self._schema_cache_key(request, renderer)
        now = time.monotonic()

        cached_local = _LOCAL_SCHEMA_CACHE.get(cache_key)
        if cached_local and cached_local[0] > now:
            _, body, content_type, disposition = cached_local
            return self._build_cached_http_response(body, content_type, disposition)

        try:
            cached_remote = cache.get(cache_key)
        except Exception:
            cached_remote = None

        if isinstance(cached_remote, tuple) and len(cached_remote) == 3:
            body, content_type, disposition = cached_remote
            with _SCHEMA_CACHE_LOCK:
                if len(_LOCAL_SCHEMA_CACHE) >= _SCHEMA_CACHE_MAX_ENTRIES:
                    _LOCAL_SCHEMA_CACHE.clear()
                _LOCAL_SCHEMA_CACHE[cache_key] = (
                    time.monotonic() + _SCHEMA_CACHE_TTL_SECONDS,
                    body,
                    content_type,
                    disposition,
                )
            return self._build_cached_http_response(body, content_type, disposition)

        with _SCHEMA_CACHE_LOCK:
            cached_local = _LOCAL_SCHEMA_CACHE.get(cache_key)
            if cached_local and cached_local[0] > time.monotonic():
                _, body, content_type, disposition = cached_local
                return self._build_cached_http_response(body, content_type, disposition)

            response = super().get(request, *args, **kwargs)
            if response.status_code != 200:
                return response

            response.accepted_renderer = renderer
            response.accepted_media_type = getattr(request, "accepted_media_type", None) or renderer.media_type
            response.renderer_context = self.get_renderer_context()
            response.render()

            body = bytes(response.content)
            content_type = response.headers.get("Content-Type", renderer.media_type)
            disposition = response.headers.get("Content-Disposition", "")
            if len(_LOCAL_SCHEMA_CACHE) >= _SCHEMA_CACHE_MAX_ENTRIES:
                _LOCAL_SCHEMA_CACHE.clear()
            _LOCAL_SCHEMA_CACHE[cache_key] = (
                time.monotonic() + _SCHEMA_CACHE_TTL_SECONDS,
                body,
                content_type,
                disposition,
            )

        try:
            cache.set(cache_key, (body, content_type, disposition), timeout=_SCHEMA_CACHE_TTL_SECONDS)
        except Exception:
            pass

        return self._build_cached_http_response(body, content_type, disposition)
