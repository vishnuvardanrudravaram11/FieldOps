"""Audit read side (M15). One shared pipeline for the viewer, the API, the compliance reports and the exports:

    organization  ->  site scope (``audit.view``)  ->  filters (``search``)

so a filter, a report and an export can never show more than the viewer itself. Rows are append-only; this module
only reads."""
from __future__ import annotations

import datetime
import uuid

from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.utils.dateparse import parse_date

from apps.core.exceptions import ValidationFailed
from apps.rbac import services as rbac

from .models import AuditLog

STATUS_ACTIONS = Q(action__endswith=".status_changed")


def _meta_action(*names):
    return Q(action__endswith=".status_changed", metadata__action__in=names)


# category key -> (label, description, Q). Prefix rules mirror the action names written by the services.
CATEGORIES = {
    "security": ("Security events", "Sign-ins, lockouts, user / role / membership changes, label scans that failed.",
                 Q(action__startswith="auth.") | Q(action__startswith="user.") | Q(action__startswith="role.")
                 | Q(action__startswith="membership.") | Q(action__startswith="organization.")
                 | Q(action__in=("qr.scan_unknown", "qr.scan_denied", "qr.scan_revoked", "portal.account_enabled",
                                 "portal.account_disabled", "portal.asset_granted", "portal.asset_revoked"))),
    "state": ("State changes", "Every lifecycle transition of requests, work orders and assets.",
              STATUS_ACTIONS | Q(action="asset.location_changed")),
    "assignment": ("Assignments", "Technician assignment, dispatch and reassignment.",
                   Q(action="work_order.reassigned") | _meta_action("assign", "dispatch")),
    "approvals": ("Approvals", "Triage, approval, rejection, supervisor review, confirmation.",
                  _meta_action("triage", "approve", "reject", "confirm", "reopen", "review", "start_review")),
    "closures": ("Closures", "Closure of requests and work orders.", _meta_action("close")),
    "equipment": ("Assets & components", "Asset creation, updates, location, component hierarchy and meters.",
                  Q(action__startswith="asset.")),
    "inventory": ("Inventory", "Stock receipts, issues, returns, transfers, adjustments and part lines.",
                  Q(action__startswith="stock.") | Q(action__startswith="part") | Q(action__startswith="warehouse.")),
    "sla": ("SLA events", "Timers, warnings, breaches and escalations.", Q(action__startswith="sla.")),
    "evidence": ("Evidence", "Uploaded files and evidence attached to records.",
                 Q(action="file.uploaded") | Q(action__endswith=".evidence_added")),
    "coverage": ("Contracts & labels", "Warranty / AMC / contract and QR label activity.",
                 Q(action__startswith="contract.") | Q(action__startswith="qr.")),
    "client": ("Client portal", "Requests, confirmations and access changes in the client portal.",
               Q(action__startswith="portal.")),
    "exports": ("Exports", "Evidence exports (audit rows and per-work-order evidence packages).", Q(action__in=("audit.exported", "audit.evidence_exported"))),
}


def organization_logs(org):
    return AuditLog.objects.for_organization(org).select_related("actor")


def visible_logs(membership, org):
    """Rows the caller may read: all of them with an organization-wide ``audit.view``, otherwise only rows of the
    caller's sites (organization-level rows without a site stay hidden from site-scoped reviewers)."""
    qs = organization_logs(org)
    scope = rbac.site_scope(membership, "audit.view")
    return qs if scope.all_sites else qs.filter(site_id__in=scope.site_ids)


def _uuid(value):
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _resolve(model, org, value, field):
    """An id, or the human reference (asset tag / work order number), inside the organization."""
    parsed = _uuid(value)
    if parsed:
        return parsed
    obj = model.objects.for_organization(org).filter(**{f"{field}__iexact": value}).first()
    return obj.pk if obj else None


def _day(value, what, strict):
    if not value:
        return None
    try:
        parsed = parse_date(value) if isinstance(value, str) else value
    except ValueError:
        parsed = None
    if parsed is None:
        if strict:
            raise ValidationFailed(f"{what} must be a date (YYYY-MM-DD).", code="invalid_date")
    return parsed


def entity_q(org, asset=None, work_order=None):
    """Audit rows that belong to one asset (itself, its work orders, requests, inspections, contracts) or to one
    work order (itself, its source request, its part lines)."""
    from apps.incidents.models import ServiceRequest
    from apps.inventory.models import WorkOrderPart
    from apps.workorders.models import WorkOrder

    q = Q(pk__in=[])
    if asset is not None:
        from apps.assets.models import Asset
        wo_ids = [str(i) for i in WorkOrder.objects.for_organization(org).filter(asset_id=asset).values_list(
            "pk", flat=True)]
        sr_ids = [str(i) for i in ServiceRequest.objects.for_organization(org).filter(asset_id=asset).values_list(
            "pk", flat=True)]
        asset_str = str(asset)
        asset_obj = Asset.objects.for_organization(org).filter(pk=asset).first()
        asset_tag = asset_obj.asset_tag if asset_obj else ""

        q = (Q(target_type="assets.asset", target_id=asset_str)
             | Q(target_type="workorders.workorder", target_id__in=wo_ids)
             | Q(target_type="incidents.servicerequest", target_id__in=sr_ids)
             | Q(before__child_id=asset_str)
             | Q(after__child_id=asset_str)
             | Q(before__parent_id=asset_str)
             | Q(after__parent_id=asset_str)
             | Q(metadata__child_id=asset_str)
             | Q(metadata__old_parent_id=asset_str)
             | Q(metadata__new_parent_id=asset_str))
        if asset_tag:
            q |= Q(metadata__child=asset_tag) | Q(metadata__child_tag=asset_tag) | Q(metadata__old_parent_tag=asset_tag) | Q(metadata__new_parent_tag=asset_tag)
    if work_order is not None:
        wo = WorkOrder.objects.for_organization(org).filter(pk=work_order).first()
        line_ids = [str(i) for i in WorkOrderPart.objects.for_organization(org).filter(
            work_order_id=work_order).values_list("pk", flat=True)]
        q |= Q(target_type="workorders.workorder", target_id=str(work_order)) | Q(
            target_type="inventory.workorderpart", target_id__in=line_ids)
        if wo is not None and wo.source_request_id:
            q |= Q(target_type="incidents.servicerequest", target_id=str(wo.source_request_id))
    return q


def search(qs, params, *, org=None, strict=True):
    """Applies the viewer / API / export filters. ``strict`` raises ValidationFailed for malformed input (UI and API
    show it); the legacy lenient mode ignores it (platform console)."""
    get = lambda k: (params.get(k) or "").strip()  # noqa: E731
    action, q, actor = get("action"), get("q"), get("actor")
    if action:
        qs = qs.filter(action__startswith=action)
    if q:
        qs = qs.filter(Q(actor_email__icontains=q) | Q(target_repr__icontains=q) | Q(action__icontains=q))
    if actor:
        qs = qs.filter(actor_email__icontains=actor)
    if get("entity_type"):
        qs = qs.filter(target_type=get("entity_type"))
    if get("entity_id"):
        qs = qs.filter(target_id=get("entity_id"))
    if get("request_id"):
        qs = qs.filter(request_id=get("request_id"))
    if get("site"):
        sid = _uuid(get("site"))
        if sid is None:
            if strict:
                _bad("Site")
            qs = qs.none()
        else:
            qs = qs.filter(site_id=sid)
    category = get("category")
    if category:
        if category not in CATEGORIES:
            if strict:
                raise ValidationFailed("Unknown category.", code="invalid_category")
        else:
            qs = qs.filter(CATEGORIES[category][2])
    module = get("module")
    if module:
        MODULE_MAP = {
            "workorders": Q(action__startswith="work_order."),
            "assets": Q(action__startswith="asset."),
            "incidents": Q(action__startswith="incident.") | Q(action__startswith="request."),
            "checklists": Q(action__startswith="inspection.") | Q(action__startswith="template.") | Q(action__startswith="finding.") | Q(action__startswith="checklist."),
            "inventory": Q(action__startswith="stock.") | Q(action__startswith="part.") | Q(action__startswith="warehouse.") | Q(action__startswith="part_line."),
            "contracts": Q(action__startswith="contract.") | Q(action__startswith="coverage."),
            "sla": Q(action__startswith="sla."),
            "portal": Q(action__startswith="portal."),
            "security": CATEGORIES["security"][2],
            "audit": Q(action__startswith="audit.") | Q(action__startswith="file."),
            "sites": Q(action__startswith="site.") | Q(action__startswith="zone.") | Q(action__startswith="calendar.") | Q(action__startswith="shift."),
            "organization": Q(action__startswith="organization.") | Q(action__startswith="membership."),
            "tenancy": Q(action__startswith="organization.") | Q(action__startswith="membership."),
            "maintenance": Q(action__startswith="maintenance."),
            "pm": Q(action__startswith="maintenance."),
            "users": Q(action__startswith="user.") | Q(action__startswith="auth."),
            "roles": Q(action__startswith="role."),
        }
        if module in MODULE_MAP:
            qs = qs.filter(MODULE_MAP[module])
        elif strict:
            raise ValidationFailed(f"Unknown module '{module}'.", code="invalid_module")
    outcome = get("outcome")
    if outcome == "failed":
        qs = qs.filter(
            Q(action__icontains="denied")
            | Q(action__icontains="failed")
            | Q(action__icontains="revoked")
            | Q(action__icontains="unknown")
            | Q(metadata__outcome="failed")
            | Q(metadata__success=False)
            | Q(action="auth.failed")
        )
    elif outcome == "success":
        failed_q = (
            Q(action__icontains="denied")
            | Q(action__icontains="failed")
            | Q(action__icontains="revoked")
            | Q(action__icontains="unknown")
            | Q(metadata__outcome="failed")
            | Q(metadata__success=False)
            | Q(action="auth.failed")
        )
        failed_ids = qs.filter(failed_q).values_list("pk", flat=True)
        qs = qs.exclude(pk__in=failed_ids)
    elif outcome:
        raise ValidationFailed(f"Invalid outcome '{outcome}'. Allowed: failed, success.", code="invalid_filter")
    if org is not None and (get("asset") or get("work_order")):
        from apps.assets.models import Asset
        from apps.workorders.models import WorkOrder

        asset = _resolve(Asset, org, get("asset"), "asset_tag") if get("asset") else None
        wo = _resolve(WorkOrder, org, get("work_order"), "order_number") if get("work_order") else None
        if (get("asset") and asset is None) or (get("work_order") and wo is None):
            qs = qs.none()
        else:
            qs = qs.filter(entity_q(org, asset, wo))
    frm, to = _day(get("from"), "From", strict), _day(get("to"), "To", strict)
    if frm and to and frm > to and strict:
        raise ValidationFailed("The start date is after the end date.", code="invalid_range")
    tz = datetime.UTC
    if frm:
        qs = qs.filter(occurred_at__gte=datetime.datetime.combine(frm, datetime.time.min, tzinfo=tz))
    if to:
        qs = qs.filter(occurred_at__lt=datetime.datetime.combine(to + datetime.timedelta(days=1), datetime.time.min,
                                                                 tzinfo=tz))
    sort = get("sort")
    if sort in ("occurred_at", "-occurred_at", "action", "-action", "actor_email", "-actor_email"):
        qs = qs.order_by(sort)
    return qs


def _bad(what):
    raise ValidationFailed(f"{what} is not a valid id.", code="invalid_id")


def filter_logs(qs, params):
    """Legacy lenient filter (platform console, existing callers)."""
    return search(qs, params, strict=False)


def entity_types(qs):
    return sorted([t for t in set(qs.order_by().values_list("target_type", flat=True).distinct()) if t])


def get_audit_dashboard_metrics(membership, org):
    """Calculates live audit & compliance overview metrics for the given membership and organization.
    Respects site scoping (audit.view) and evaluates directly in PostgreSQL.
    """
    from django.utils import timezone

    base_qs = visible_logs(membership, org)
    agg_qs = base_qs.order_by()

    now = timezone.now()
    today_start = datetime.datetime.combine(now.date(), datetime.time.min, tzinfo=datetime.UTC)
    security_q = CATEGORIES["security"][2]
    workflow_q = CATEGORIES["state"][2]
    record_mods_q = Q(action__endswith=".updated") | Q(action__endswith=".created") | Q(action__endswith=".modified")
    failed_denied_q = (
        Q(action__icontains="denied")
        | Q(action__icontains="failed")
        | Q(action__icontains="revoked")
        | Q(action__icontains="unknown")
        | Q(metadata__outcome="failed")
        | Q(metadata__success=False)
        | Q(action="auth.failed")
    )
    evidence_q = (
        Q(action__in=("audit.exported", "audit.evidence_exported", "file.uploaded"))
        | Q(action__endswith=".evidence_added")
    )

    # Module distribution breakdown
    module_definitions = [
        ("Work Orders", Q(action__startswith="work_order.")),
        ("Assets", Q(action__startswith="asset.")),
        ("Incidents & Requests", Q(action__startswith="incident.") | Q(action__startswith="request.")),
        ("Checklists", Q(action__startswith="inspection.") | Q(action__startswith="template.") | Q(action__startswith="finding.")),
        ("Inventory", Q(action__startswith="stock.") | Q(action__startswith="part.") | Q(action__startswith="warehouse.")),
        ("Contracts & Warranty", Q(action__startswith="contract.") | Q(action__startswith="coverage.")),
        ("SLA Management", Q(action__startswith="sla.")),
        ("Client Portal", Q(action__startswith="portal.")),
        ("Sites & Locations", Q(action__startswith="site.") | Q(action__startswith="zone.") | Q(action__startswith="calendar.") | Q(action__startswith="shift.")),
        ("Organization & Members", Q(action__startswith="organization.") | Q(action__startswith="membership.")),
        ("Security & Access", security_q),
        ("Audit & Exports", Q(action__startswith="audit.") | Q(action__startswith="file.")),
    ]

    agg = agg_qs.aggregate(
        total_events=Count("id"),
        today_events=Count("id", filter=Q(occurred_at__gte=today_start)),
        security_events=Count("id", filter=security_q),
        workflow_events=Count("id", filter=workflow_q),
        record_modification_events=Count("id", filter=record_mods_q),
        failed_denied_events=Count("id", filter=failed_denied_q),
        evidence_events=Count("id", filter=evidence_q),
        **{f"mod_{idx}": Count("id", filter=mod_q) for idx, (_lbl, mod_q) in enumerate(module_definitions)},
    )

    total_events = agg["total_events"] or 0
    today_events = agg["today_events"] or 0
    security_events = agg["security_events"] or 0
    workflow_events = agg["workflow_events"] or 0
    record_modification_events = agg["record_modification_events"] or 0
    failed_denied_events = agg["failed_denied_events"] or 0
    evidence_events = agg["evidence_events"] or 0

    module_dist = []
    for idx, (mod_label, _mod_q) in enumerate(module_definitions):
        cnt = agg[f"mod_{idx}"] or 0
        if cnt > 0 or total_events == 0:
            pct = round((cnt / total_events * 100), 1) if total_events > 0 else 0.0
            module_dist.append({"label": mod_label, "count": cnt, "pct": pct})
    module_dist.sort(key=lambda x: x["count"], reverse=True)

    # Top action distribution breakdown
    top_actions = list(agg_qs.values("action").annotate(count=Count("id")).order_by("-count")[:6])
    action_dist = []
    for item in top_actions:
        pct = round((item["count"] / total_events * 100), 1) if total_events > 0 else 0.0
        action_dist.append({"label": item["action"], "count": item["count"], "pct": pct})

    # 7-day activity trend in a single grouped query
    start_day = (now - datetime.timedelta(days=6)).date()
    end_day = now.date() + datetime.timedelta(days=1)
    week_start = datetime.datetime.combine(start_day, datetime.time.min, tzinfo=datetime.UTC)
    week_end = datetime.datetime.combine(end_day, datetime.time.min, tzinfo=datetime.UTC)
    day_counts = {
        row["day"]: row["count"]
        for row in (
            agg_qs.filter(occurred_at__gte=week_start, occurred_at__lt=week_end)
            .annotate(day=TruncDate("occurred_at", tzinfo=datetime.UTC))
            .values("day")
            .annotate(count=Count("id"))
        )
    }
    daily_trend = []
    for i in range(6, -1, -1):
        day_date = (now - datetime.timedelta(days=i)).date()
        daily_trend.append({
            "day": day_date.strftime("%b %d"),
            "date": day_date.isoformat(),
            "count": day_counts.get(day_date, 0),
        })
    max_day = max([d["count"] for d in daily_trend] + [1])
    for d in daily_trend:
        d["pct"] = round((d["count"] / max_day * 100), 1)

    # Recent activities
    recent_activities = list(base_qs.select_related("actor")[:8])

    # Recent exports
    recent_exports = list(base_qs.filter(action__in=("audit.exported", "audit.evidence_exported"))[:5])

    return {
        "total_events": total_events,
        "today_events": today_events,
        "security_events": security_events,
        "workflow_events": workflow_events,
        "record_modification_events": record_modification_events,
        "failed_denied_events": failed_denied_events,
        "evidence_events": evidence_events,
        "module_distribution": module_dist,
        "action_distribution": action_dist,
        "daily_trend": daily_trend,
        "recent_activities": recent_activities,
        "recent_exports": recent_exports,
    }
