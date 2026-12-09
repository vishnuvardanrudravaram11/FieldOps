import fnmatch
import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from django.db import models, transaction
from django.utils import timezone

from apps.core.models import IntegrationEvent, WebhookEndpoint
from apps.core.net import validate_webhook_url
from apps.core.tenant import tenant_context

logger = logging.getLogger(__name__)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects on outbound webhooks to prevent SSRF redirect bypasses."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            newurl, code, f"Webhook HTTP redirects are disabled ({code}).", headers, fp
        )


def _build_webhook_opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        _NoRedirectHandler(),
        urllib.request.UnknownHandler(),
    ):
        opener.add_handler(handler)
    return opener


_WEBHOOK_OPENER = _build_webhook_opener()


def _send_webhook_request(req: urllib.request.Request, *, timeout: int = 5):
    return _WEBHOOK_OPENER.open(req, timeout=timeout)

# Registry of handlers for integration events: event_type -> list of callables
_HANDLERS: dict[str, list[Callable[[IntegrationEvent], Any]]] = {}


def register_handler(event_type: str, handler: Callable[[IntegrationEvent], Any]) -> None:
    """Register an asynchronous consumer/sink for an integration event type."""
    if event_type not in _HANDLERS:
        _HANDLERS[event_type] = []
    if handler not in _HANDLERS[event_type]:
        _HANDLERS[event_type].append(handler)


def get_handlers(event_type: str) -> list[Callable[[IntegrationEvent], Any]]:
    handlers = list(_HANDLERS.get(event_type, []))
    # Support wildcard handlers
    if "*" in _HANDLERS:
        handlers.extend(_HANDLERS["*"])
    return handlers


def publish_integration_event(
    organization,
    event_type: str,
    aggregate_type: str,
    aggregate_id: Any,
    payload: dict,
    metadata: dict | None = None,
) -> IntegrationEvent:
    """Transactionally persist an event to the IntegrationEvent outbox table.
    Ensures events are saved atomically with business mutations in the current transaction.
    """
    event = IntegrationEvent(
        organization=organization,
        event_type=str(event_type),
        aggregate_type=str(aggregate_type),
        aggregate_id=str(aggregate_id),
        payload=payload or {},
        metadata=metadata or {},
        status=IntegrationEvent.Status.PENDING,
    )
    event.full_clean(exclude=["organization"], validate_unique=False, validate_constraints=False)
    event.save()
    return event


def deliver_event(event: IntegrationEvent) -> bool:
    """Deliver a single integration event to registered handlers.
    Returns True on success, raises exception on failure.
    """
    handlers = get_handlers(event.event_type)
    for handler in handlers:
        handler(event)
    return True


def dispatch_webhooks(event: IntegrationEvent) -> None:
    """Deliver an IntegrationEvent to active matching WebhookEndpoints for its organization."""
    endpoints = list(
        WebhookEndpoint.objects.unscoped().filter(
            organization_id=event.organization_id,
            is_active=True,
        )
    )
    if not endpoints:
        return

    body_obj = {
        "id": str(event.pk),
        "event_type": event.event_type,
        "aggregate_type": event.aggregate_type,
        "aggregate_id": event.aggregate_id,
        "payload": event.payload,
        "metadata": event.metadata,
        "created_at": event.created_at.isoformat() if event.created_at else None,
    }
    body_bytes = json.dumps(body_obj, default=str, sort_keys=True).encode("utf-8")

    for endpoint in endpoints:
        patterns = [p.strip() for p in (endpoint.event_pattern or "*").split(",") if p.strip()] or ["*"]
        if not any(fnmatch.fnmatchcase(event.event_type, pat) for pat in patterns):
            continue
        target_url = validate_webhook_url(endpoint.target_url)

        secret = (endpoint.secret_token or "").encode("utf-8")
        signature = hmac.new(secret, body_bytes, hashlib.sha256).hexdigest()
        req = urllib.request.Request(
            target_url,
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "X-FieldOps-Signature": signature,
                "X-FieldOps-Event": event.event_type,
            },
            method="POST",
        )
        try:
            with _send_webhook_request(req, timeout=5) as resp:
                status_code = getattr(resp, "status", 200)
                if status_code >= 400:
                    raise RuntimeError(f"Webhook endpoint {endpoint.pk} returned HTTP {status_code}")
        except Exception as exc:
            logger.warning(
                "Webhook delivery attempt failed for endpoint %s (event %s): %s",
                endpoint.pk,
                event.pk,
                exc,
            )
            raise



register_handler("*", dispatch_webhooks)


@transaction.atomic
def process_single_event(event_id: str) -> IntegrationEvent:
    """Process a single event with row locking, idempotency check, and retry tracking."""
    event = (
        IntegrationEvent.objects.unscoped()
        .select_for_update(skip_locked=True)
        .select_related("organization")
        .filter(pk=event_id)
        .first()
    )
    if not event:
        return None
    if event.status in (IntegrationEvent.Status.PUBLISHED, IntegrationEvent.Status.FAILED):
        return event
    if event.retry_count >= event.max_retries:
        if event.status != IntegrationEvent.Status.FAILED:
            event.status = IntegrationEvent.Status.FAILED
            event.save(update_fields=["status", "updated_at"])
        return event

    with tenant_context(event.organization):
        event.status = IntegrationEvent.Status.PROCESSING
        event.save(update_fields=["status", "updated_at"])

        try:
            deliver_event(event)
            event.status = IntegrationEvent.Status.PUBLISHED
            event.published_at = timezone.now()
            event.error_message = ""
            event.save(update_fields=["status", "published_at", "error_message", "updated_at"])
        except Exception as exc:
            logger.exception("Failed delivering IntegrationEvent %s: %s", event.pk, exc)
            event.retry_count += 1
            event.error_message = str(exc)
            if event.retry_count >= event.max_retries:
                event.status = IntegrationEvent.Status.FAILED
            else:
                event.status = IntegrationEvent.Status.PENDING
            event.save(update_fields=["status", "retry_count", "error_message", "updated_at"])

    return event


def process_pending_events(batch_size: int = 50) -> int:
    """Fetch and process pending integration events across all tenants using SKIP LOCKED."""
    processed_count = 0
    candidate_ids = list(
        IntegrationEvent.objects.unscoped()
        .filter(
            status=IntegrationEvent.Status.PENDING,
            retry_count__lt=models.F("max_retries"),
        )
        .order_by("created_at")
        .values_list("pk", flat=True)[:batch_size]
    )

    for event_id in candidate_ids:
        res = process_single_event(str(event_id))
        if res and res.status == IntegrationEvent.Status.PUBLISHED:
            processed_count += 1

    return processed_count
