"""M11 read side. Trackings, breaches and events are restricted to the organization AND the sites where the caller
holds ``sla.view`` (the site of the tracked request / work order); profiles are organization configuration
(``sla.manage``). ``metrics`` is the data contract M14 will build its dashboards on (no UI here)."""
from __future__ import annotations

import uuid
from datetime import UTC, datetime

from django.db.models import Count, Prefetch, Q
from django.db.models.functions import TruncDate

from apps.rbac import services as rbac
from apps.sites.selectors import scoped_get

from .models import RESOLUTION, RESPONSE, EscalationRule, SLABreach, SLAEvent, SLAProfile, SLATracking


def _uuid_or_none(value):
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _uuid_filter(qs, params, param, field):
    value = (params.get(param) or "").strip()
    if value:
        parsed = _uuid_or_none(value)
        return qs.filter(**{field: parsed}) if parsed else qs.none()
    return qs


# --- profiles -------------------------------------------------------------------------------------------------------------


def profiles_for(org):
    return (
        SLAProfile.objects.for_organization(org)
        .select_related("site", "client__user", "asset", "asset_category", "calendar")
        .prefetch_related(
            "targets",
            Prefetch("rules", queryset=EscalationRule.objects.select_related("notify_role")),
        )
    )


def get_profile(org, pk) -> SLAProfile:
    return scoped_get(profiles_for(org), pk, "SLA profile")


# --- trackings ------------------------------------------------------------------------------------------------------------


def trackings_for(membership, org):
    scope = rbac.site_scope(membership, "sla.view")
    qs = SLATracking.objects.for_organization(org).select_related("profile", "request", "work_order", "site").prefetch_related(
        "pause_events__paused_by", "pause_events__approved_by")
    return scope.filter(qs, "site_id")


def get_tracking(membership, org, pk) -> SLATracking:
    return scoped_get(trackings_for(membership, org), pk, "SLA tracking")


def filter_trackings(qs, params):
    qs = _uuid_filter(qs, params, "site", "site_id")
    qs = _uuid_filter(qs, params, "profile", "profile_id")
    qs = _uuid_filter(qs, params, "request", "request_id")
    qs = _uuid_filter(qs, params, "work_order", "work_order_id")
    status = (params.get("status") or "").strip()
    if status:
        qs = qs.filter(status=status) if status in SLATracking.Status.values else qs.none()
    priority = (params.get("priority") or "").strip()
    if priority:
        qs = qs.filter(priority=priority)
    kind = (params.get("subject") or "").strip()
    if kind == "REQUEST":
        qs = qs.filter(request__isnull=False)
    elif kind == "WORK_ORDER":
        qs = qs.filter(work_order__isnull=False)
    if (params.get("breached") or "") in ("1", "true"):
        qs = qs.filter(Q(response_state__in=("BREACHED", "MET_LATE")) | Q(resolution_state__in=("BREACHED", "MET_LATE")))
    q = (params.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(request__number__icontains=q)
            | Q(work_order__order_number__icontains=q)
            | Q(request__title__icontains=q)
            | Q(work_order__title__icontains=q)
            | Q(profile__name__icontains=q)
            | Q(site__code__icontains=q)
        )
    return qs.order_by("-started_at", "-id")


def events_for(org, tracking):
    return SLAEvent.objects.for_organization(org).filter(tracking=tracking).select_related("actor", "rule")


def tracking_for_request(membership, org, request_obj):
    """The SLA panel of a request page (None when no profile applied or the caller lacks ``sla.view``)."""
    return trackings_for(membership, org).filter(request=request_obj).first()


def tracking_for_work_order(membership, org, wo):
    qs = trackings_for(membership, org)
    direct = qs.filter(work_order=wo).first()
    if direct is not None or not wo.source_request_id:
        return direct
    return qs.filter(request_id=wo.source_request_id).first()


# --- breaches -------------------------------------------------------------------------------------------------------------


def breaches_for(membership, org):
    scope = rbac.site_scope(membership, "sla.view")
    qs = SLABreach.objects.for_organization(org).select_related(
        "tracking__request", "tracking__work_order", "profile", "site", "acknowledged_by")
    return scope.filter(qs, "site_id")


def get_breach(membership, org, pk) -> SLABreach:
    return scoped_get(breaches_for(membership, org), pk, "SLA breach")


def filter_breaches(qs, params):
    qs = _uuid_filter(qs, params, "site", "site_id")
    qs = _uuid_filter(qs, params, "tracking", "tracking_id")
    status = (params.get("status") or "").strip()
    if status:
        qs = qs.filter(status=status) if status in SLABreach.Status.values else qs.none()
    kind = (params.get("target") or "").strip()
    if kind:
        qs = qs.filter(target_kind=kind)
    q = (params.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(tracking__request__number__icontains=q)
            | Q(tracking__work_order__order_number__icontains=q)
            | Q(tracking__request__title__icontains=q)
            | Q(tracking__work_order__title__icontains=q)
            | Q(profile__name__icontains=q)
            | Q(site__code__icontains=q)
        )
    return qs.order_by("-breached_at", "-id")


# --- metrics (the data contract for M14) -------------------------------------------------------------------------------------


def _bucket_from_counts(met: int, late: int, breached: int, pending: int, not_applicable: int) -> dict:
    finished = met + late + breached
    return {
        "met": met,
        "met_late": late,
        "breached": breached,
        "pending": pending,
        "not_applicable": not_applicable,
        "compliance_percent": round(100 * met / finished, 1) if finished else None,
    }


def _bucket(qs, field: str) -> dict:
    counts = {r[field]: r["n"] for r in qs.order_by().values(field).annotate(n=Count("id"))}
    return _bucket_from_counts(
        counts.get("MET", 0),
        counts.get("MET_LATE", 0),
        counts.get("BREACHED", 0),
        counts.get("PENDING", 0),
        counts.get("NOT_APPLICABLE", 0),
    )


def _summarize_trackings(qs) -> dict:
    agg = qs.order_by().aggregate(
        trackings=Count("id"),
        active=Count("id", filter=Q(status="ACTIVE")),
        at_risk=Count("id", filter=Q(status="AT_RISK")),
        breached=Count("id", filter=Q(status="BREACHED")),
        paused=Count("id", filter=Q(status="PAUSED")),
        resp_met=Count("id", filter=Q(response_state="MET")),
        resp_late=Count("id", filter=Q(response_state="MET_LATE")),
        resp_breached=Count("id", filter=Q(response_state="BREACHED")),
        resp_pending=Count("id", filter=Q(response_state="PENDING")),
        resp_na=Count("id", filter=Q(response_state="NOT_APPLICABLE")),
        res_met=Count("id", filter=Q(resolution_state="MET")),
        res_late=Count("id", filter=Q(resolution_state="MET_LATE")),
        res_breached=Count("id", filter=Q(resolution_state="BREACHED")),
        res_pending=Count("id", filter=Q(resolution_state="PENDING")),
        res_na=Count("id", filter=Q(resolution_state="NOT_APPLICABLE")),
    )
    return {
        "trackings": agg["trackings"] or 0,
        "active": agg["active"] or 0,
        "at_risk": agg["at_risk"] or 0,
        "breached": agg["breached"] or 0,
        "paused": agg["paused"] or 0,
        "response": _bucket_from_counts(
            agg["resp_met"] or 0,
            agg["resp_late"] or 0,
            agg["resp_breached"] or 0,
            agg["resp_pending"] or 0,
            agg["resp_na"] or 0,
        ),
        "resolution": _bucket_from_counts(
            agg["res_met"] or 0,
            agg["res_late"] or 0,
            agg["res_breached"] or 0,
            agg["res_pending"] or 0,
            agg["res_na"] or 0,
        ),
    }


def metrics_for_trackings(qs, membership, org) -> dict:
    """Calculate SLA metrics over a specific tracking queryset (honouring active filters)."""
    breaches = breaches_for(membership, org).filter(tracking__in=qs.values("pk"))
    breach_agg = breaches.order_by().aggregate(
        breaches_total=Count("id"),
        breaches_open=Count("id", filter=Q(status=SLABreach.Status.OPEN)),
    )
    return {
        **_summarize_trackings(qs),
        "breaches_total": breach_agg["breaches_total"] or 0,
        "breaches_open": breach_agg["breaches_open"] or 0,
    }


def metrics(membership, org, *, since: datetime | None = None, until: datetime | None = None) -> dict:
    """Real aggregates over the caller's visible trackings started in [since, until]: per-target outcome counts and
    compliance (on-time / decided), open breaches by target and priority, escalated breaches, paused trackings."""
    qs = trackings_for(membership, org)
    if since:
        qs = qs.filter(started_at__gte=since)
    if until:
        qs = qs.filter(started_at__lte=until)
    breaches = breaches_for(membership, org).filter(tracking__in=qs.values("pk"))
    breach_agg = breaches.order_by().aggregate(
        breaches_total=Count("id"),
        breaches_open=Count("id", filter=Q(status=SLABreach.Status.OPEN)),
        breaches_escalated=Count("id", filter=Q(escalation_level__gt=0)),
    )
    open_breaches = breaches.filter(status=SLABreach.Status.OPEN)
    by_priority = {}
    for r in open_breaches.order_by().values("target_kind", "priority").annotate(n=Count("id")):
        by_priority.setdefault(r["target_kind"].lower(), {})[r["priority"]] = r["n"]
    breach_trend = {
        row["day"].isoformat(): row["n"]
        for row in (
            breaches.order_by()
            .filter(breached_at__isnull=False)
            .annotate(day=TruncDate("breached_at", tzinfo=UTC))
            .values("day")
            .annotate(n=Count("id"))
        )
        if row["day"]
    }
    return {
        **_summarize_trackings(qs),
        "breaches_total": breach_agg["breaches_total"] or 0,
        "breaches_open": breach_agg["breaches_open"] or 0,
        "breaches_open_by_priority": by_priority,
        "breaches_escalated": breach_agg["breaches_escalated"] or 0,
        "breach_trend": breach_trend,
        "targets": [RESPONSE, RESOLUTION],
    }
