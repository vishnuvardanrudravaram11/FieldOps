from __future__ import annotations

import logging

from django.db import transaction

from .models import Notification

logger = logging.getLogger(__name__)


def _safe_delay_notification(pks: list[str]):
    from .tasks import send_notification_email

    try:
        send_notification_email.delay(pks)
    except Exception:
        logger.exception("Failed to queue notification emails for %s notification(s)", len(pks))


def notify(org, recipients, *, title: str, body: str = "", link: str = "", level: str = Notification.Level.INFO,
           source: str = "", email: bool = False) -> list[Notification]:
    """Creates in-app notifications for each recipient (users with an ACTIVE membership in ``org``);
    optionally also emails them through Celery. Recipients outside the organization are ignored."""
    from apps.core.tenant import get_current_org
    from apps.tenancy.models import Membership

    ids = {getattr(r, "pk", r) for r in recipients if r is not None}
    if not ids:
        return []
    ctx = get_current_org()
    if ctx is not None and org.pk != ctx.pk:
        raise ValueError("Cross-tenant write blocked: object organization differs from active tenant.")
    user_ids = list(
        Membership.objects.unscoped()
        .filter(organization=org, user_id__in=ids, status=Membership.Status.ACTIVE)
        .values_list("user_id", flat=True)
    )
    if not user_ids:
        return []
    created = [
        Notification(
            organization=org,
            recipient_id=uid,
            title=title[:160],
            body=body,
            link=link[:300],
            level=level,
            source=source[:60],
        )
        for uid in user_ids
    ]
    Notification.objects.bulk_create(created)
    if email and created:
        pks = [str(n.pk) for n in created]
        transaction.on_commit(lambda: _safe_delay_notification(pks))
    return created


def unread_count(org, user) -> int:
    return Notification.objects.for_organization(org).filter(recipient=user, read_at__isnull=True).count()


def mark_all_read(org, user) -> int:
    from django.utils import timezone

    return Notification.objects.for_organization(org).filter(recipient=user, read_at__isnull=True).update(
        read_at=timezone.now()
    )
