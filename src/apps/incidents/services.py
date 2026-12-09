"""M05 service layer (incident / service-request workflow, evidence, downtime).

Callers (API/UI) resolve objects through organization- and site-scoped selectors and check permissions with the
target site first; services enforce integrity (tenant ownership of every reference, lifecycle rules, append-only
history, one audit record per change) inside one transaction.

Boundary with M06: M05 may CREATE a work order from an approved request (``create_work_order_for_request``) but
never runs the work-order lifecycle. M06 reports back through the ``on_work_order_*`` hooks below, which are the
only way the SYSTEM actions of the request workflow are applied.
"""
from __future__ import annotations

from datetime import timedelta

from django.db import models, transaction
from django.utils import timezone

from apps.assets.models import Asset
from apps.audit import services as audit
from apps.core.exceptions import Conflict, ValidationFailed
from apps.core.sequences import next_number
from apps.files import services as files

from .models import Downtime, ServiceRequest, ServiceRequestComment, ServiceRequestHistory
from .workflow import (
    ACTION_PERMISSIONS,
    ACTIVE_INCIDENT_STATUSES,
    APPROVED,
    CLOSED,
    IN_SERVICE,
    NEW,
    NON_BLOCKING_STATUSES,
    REASON_REQUIRED,
    REJECTED,
    REQUEST_STATUS,
    RESOLVED,
    TRIAGED,
    WORK_ORDER_CREATED,
)


class DuplicateIncidentError(Conflict):
    """Raised when one or more existing active incidents match candidate details on the same asset."""

    def __init__(self, duplicates: list[dict], message="Possible duplicate incident detected.",
                 code="duplicate_incident_detected"):
        super().__init__(message, code=code)
        self.duplicates = duplicates


SNAPSHOT = [
    "title", "description", "severity", "kind", "service_impact", "impact_notes",
    "failure_category", "assigned_team", "occurred_at",
]
_EDITABLE = {
    "title", "description", "severity", "service_impact", "impact_notes",
    "failure_category", "assigned_team", "occurred_at", "downtime_started_at",
}
_SEVERITY_TO_PRIORITY = {"LOW": "LOW", "MEDIUM": "MEDIUM", "HIGH": "HIGH", "CRITICAL": "CRITICAL"}
_FUTURE_SLACK = timedelta(minutes=5)
_MAX_PAST_DAYS = timedelta(days=90)


def _sla():
    """M11 contract (lazy import: M11 depends on the M05 models)."""
    from apps.sla import services as sla

    return sla


def _clean_title(title: str) -> str:
    title = (title or "").strip()
    if len(title) < 3:
        raise ValidationFailed("A title of at least 3 characters is required.", code="title_required")
    return title


def _check_time(value, what: str, max_past: timedelta | None = None):
    if value is not None:
        now = timezone.now()
        if value > now + _FUTURE_SLACK:
            raise ValidationFailed(f"{what} cannot be in the future.", code="future_time")
        if max_past is not None and value < now - max_past:
            raise ValidationFailed(f"{what} cannot be more than 90 days in the past.", code="past_time_limit")


def _history(sr, *, from_status, to_status, action, reason, actor, source):
    ServiceRequestHistory(organization=sr.organization, request=sr, from_status=from_status, to_status=to_status,
                          action=action, reason=(reason or "")[:500], changed_by=actor, source=source).save()


# --- duplicate detection -----------------------------------------------------------------------------------


def _report_text_matches(candidate: str, existing: str) -> bool:
    """Compare report text conservatively, allowing small wording changes and shared key terms."""
    import difflib
    import re

    def _normalize_text(value: str) -> str:
        return " ".join(re.findall(r"[a-z0-9]+", (value or "").casefold()))

    candidate, existing = _normalize_text(candidate), _normalize_text(existing)
    if not candidate or not existing:
        return False
    if candidate == existing or candidate in existing or existing in candidate:
        return True
    if difflib.SequenceMatcher(None, candidate, existing).ratio() >= 0.72:
        return True
    ignored = {"the", "and", "for", "with", "from", "not", "this", "that", "has", "have", "been", "in", "on", "of", "to"}
    left = {word for word in candidate.split() if len(word) >= 3 and word not in ignored}
    right = {word for word in existing.split() if len(word) >= 3 and word not in ignored}
    shared = left & right
    return len(shared) >= 2 and len(shared) / max(len(left), len(right)) >= 0.5


def find_duplicate_incidents(org, *, asset_id, kind: str = "INCIDENT", failure_category: str = "",
                            service_impact: str = "", severity: str = "", description: str = "",
                            title: str = "", exclude_pk=None) -> list[dict]:
    """Find open reports for the same asset and type whose description matches the new report.

    If either description is blank, title is used as the fallback matching text. Terminal statuses and
    linked duplicate follow-ups never block a report.
    """
    if not asset_id:
        return []

    qs = ServiceRequest.objects.for_organization(org).filter(
        asset_id=asset_id,
        kind=kind,
        status__in=ACTIVE_INCIDENT_STATUSES,
    ).exclude(status__in=NON_BLOCKING_STATUSES).exclude(duplicate_of__isnull=False).select_related(
        "asset", "asset__category", "asset__site", "reported_by__user"
    )
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)

    requests = list(qs.order_by("-created_at"))
    if not requests:
        return []
    matched_srs = []
    for sr in requests:
        text_match = False
        if description.strip() and sr.description.strip():
            text_match = _report_text_matches(description, sr.description)
        elif title.strip() and sr.title.strip():
            text_match = _report_text_matches(title, sr.title)
        if text_match:
            matched_srs.append(sr)
    if not matched_srs:
        return []

    matched_ids = [sr.pk for sr in matched_srs]
    downtime_by_request = {
        item.request_id: item
        for item in Downtime.objects.for_organization(org).filter(request_id__in=matched_ids)
    }
    from . import selectors as incident_selectors
    wos_by_request = incident_selectors.attach_linked_work_orders(org, matched_srs)

    matches = []
    for sr in matched_srs:
        req_wos = wos_by_request.get(sr.pk) or []
        wo = next((w for w in req_wos if w.get("status") not in ("CANCELLED", "CLOSED")), None) or (req_wos[0] if req_wos else None)
        downtime = downtime_by_request.get(sr.pk)
        wo_num = wo.get("order_number") or wo.get("number") if wo else None
        wo_status = None
        if wo:
            from apps.workorders.models import WorkOrder
            wo_status = dict(WorkOrder.Status.choices).get(wo.get("status"), wo.get("status"))
        matches.append({
            "id": str(sr.pk),
            "number": sr.number,
            "status": sr.status,
            "status_display": sr.get_status_display(),
            "kind": sr.kind,
            "kind_display": sr.get_kind_display(),
            "title": sr.title,
            "description": sr.description,
            "asset_tag": sr.asset.asset_tag,
            "asset_name": sr.asset.name,
            "site_code": sr.site.code,
            "severity": sr.severity,
            "severity_display": sr.get_severity_display(),
            "service_impact": sr.service_impact,
            "service_impact_display": sr.get_service_impact_display(),
            "impact_notes": sr.impact_notes,
            "failure_category": sr.failure_category or (sr.asset.category.name if sr.asset.category else ""),
            "assigned_team": sr.assigned_team_display,
            "linked_work_order": wo_num,
            "linked_work_order_status": wo_status,
            "created_at": sr.created_at.isoformat(),
            "created_at_display": sr.created_at.strftime("%Y-%m-%d %H:%M"),
            "occurred_at_display": sr.occurred_at.strftime("%Y-%m-%d %H:%M") if sr.occurred_at else None,
            "downtime_started_at_display": downtime.started_at.strftime("%Y-%m-%d %H:%M") if downtime else None,
            "reported_by": sr.reported_by.user.display_name,
        })

    return matches


# --- create / edit -------------------------------------------------------------------------------------------


def create_request(org, *, asset, reporter, title: str, description: str = "", kind: str = "INCIDENT",
                   severity: str = "MEDIUM", service_impact: str = "NONE", impact_notes: str = "",
                   failure_category: str = "", assigned_team: str = "",
                   override_duplicate: bool = False, override_reason: str = "",
                   duplicate_of=None,
                   occurred_at=None, downtime_started_at=None, actor, request=None) -> ServiceRequest:
    """Reports an incident / service request against an asset. ``reporter`` is the actor's Membership.
    Supports simultaneous submissions via row-level transaction lock on the asset, and enforces
    duplicate detection across active incidents on the same asset.
    """
    if asset.organization_id != org.pk:
        raise ValidationFailed("Asset belongs to a different organization.", code="cross_tenant_asset")
    if asset.status in ("RETIRED", "DISPOSED"):
        raise Conflict("Retired or disposed assets cannot have new requests.", code="asset_terminal")
    if reporter.organization_id != org.pk:
        raise ValidationFailed("Reporter belongs to a different organization.", code="cross_tenant_reporter")
    if kind not in ServiceRequest.Kind.values:
        raise ValidationFailed("Unknown request type.", code="invalid_kind")
    if severity not in ServiceRequest.Severity.values:
        raise ValidationFailed("Unknown severity.", code="invalid_severity")
    if service_impact not in ServiceRequest.Impact.values:
        raise ValidationFailed("Unknown service impact.", code="invalid_impact")

    # Concurrency control & duplicate check inside serialized transaction
    duplicates = []
    dup_records = None
    with transaction.atomic():
        locked_asset = Asset.objects.select_for_update().get(pk=asset.pk)
        if not duplicate_of:
            duplicates = find_duplicate_incidents(
                org, asset_id=locked_asset.pk, kind=kind, failure_category=failure_category,
                service_impact=service_impact, severity=severity,
                description=description, title=title,
            )
        if duplicates and not override_duplicate:
            dup_records = list(duplicates)

    if dup_records:
        for dup in dup_records:
            target_sr = ServiceRequest.objects.filter(pk=dup["id"]).first()
            audit.record(
                "incident.duplicate_detected",
                actor=actor,
                organization=org,
                target=target_sr,
                metadata={
                    "existing_number": dup["number"],
                    "asset": asset.asset_tag,
                    "attempted_title": title,
                    "attempted_severity": severity,
                },
                request=request,
            )
        raise DuplicateIncidentError(
            duplicates=dup_records,
            message=f"Possible duplicate incident detected: {dup_records[0]['number']}.",
            code="duplicate_incident_detected",
        )

    if duplicates and override_duplicate:
        override_reason = (override_reason or "").strip()
        if len(override_reason) < 3:
            raise ValidationFailed(
                "A mandatory override reason of at least 3 characters is required to create a duplicate incident.",
                code="override_reason_required",
            )

    occurred_at = occurred_at or downtime_started_at or timezone.now()
    _check_time(occurred_at, "The time of the failure", max_past=_MAX_PAST_DAYS)
    _check_time(downtime_started_at, "The downtime start", max_past=_MAX_PAST_DAYS)
    if downtime_started_at is not None and occurred_at is not None and downtime_started_at < occurred_at:
        raise ValidationFailed(
            "The downtime start cannot be before the incident occurred.",
            code="downtime_start_before_occurred",
        )
    prefix = "INC" if kind == "INCIDENT" else "SR"

    with transaction.atomic():
        locked_asset = Asset.objects.select_for_update(of=("self",)).select_related("site").get(pk=asset.pk)
        sr = ServiceRequest(
            organization=org, number=next_number(org, f"request.{kind.lower()}", prefix), kind=kind,
            title=_clean_title(title), description=(description or "").strip(), severity=severity,
            service_impact=service_impact, impact_notes=(impact_notes or "").strip()[:500],
            failure_category=(failure_category or "").strip()[:100],
            assigned_team=(assigned_team or "").strip()[:100],
            duplicate_of=duplicate_of,
            override_reason=(override_reason or "").strip()[:500],
            asset=locked_asset,
            site=locked_asset.site, status=NEW, reported_by=reporter, occurred_at=occurred_at)
        sr.save()
        _history(sr, from_status="", to_status=NEW, action="report", reason="", actor=actor, source="manual")

        audit.record("incident.created", actor=actor, organization=org, target=sr,
                     after={**audit.snapshot(sr, SNAPSHOT), "asset": locked_asset.asset_tag, "site": locked_asset.site.code,
                            "number": sr.number}, request=request)

        if duplicates and override_duplicate:
            audit.record(
                "incident.duplicate_overridden",
                actor=actor,
                organization=org,
                target=sr,
                metadata={
                    "override_reason": override_reason,
                    "duplicate_numbers": [d["number"] for d in duplicates],
                },
                request=request,
            )

        if downtime_started_at is not None:
            _write_downtime(sr, started_at=downtime_started_at, ended_at=None, actor=actor, request=request)
        _sla().on_request_created(sr)  # M11: the SLA starts from the persisted created_at

        # Automatic warranty / AMC coverage check
        try:
            with transaction.atomic():
                from apps.contracts import services as contracts
                ref_date = occurred_at.date() if occurred_at else None
                cov_res = contracts.evaluate(org, locked_asset, on=ref_date, work_type="CORRECTIVE")
                audit.record("incident.coverage_evaluated", actor=actor, organization=org, target=sr,
                             after={"eligible": cov_res.eligible, "covered": cov_res.covered,
                                    "agreement": cov_res.best.agreement.reference if cov_res.best else None,
                                    "reason": cov_res.reason[:500]}, request=request)
        except Exception:
            pass

        return sr


@transaction.atomic
def link_duplicate_request(existing_sr: ServiceRequest, *, reporter, actor, title: str = "",
                           description: str = "", notes: str = "", severity: str | None = None,
                           service_impact: str | None = None, failure_category: str | None = None,
                           assigned_team: str | None = None, request=None) -> ServiceRequest:
    """Links a new report to an existing active incident instead of creating a duplicate ticket."""
    existing_sr = ServiceRequest.objects.select_for_update().get(pk=existing_sr.pk)
    if existing_sr.status not in ACTIVE_INCIDENT_STATUSES or existing_sr.duplicate_of_id is not None:
        raise Conflict("This incident is no longer open for linked reports. Refresh and review the current matches.",
                       code="duplicate_target_unavailable")
    org = existing_sr.organization

    title_clean = _clean_title(title or f"Follow-up for {existing_sr.number}")
    severity = severity or existing_sr.severity
    service_impact = service_impact or existing_sr.service_impact
    if severity not in ServiceRequest.Severity.values or service_impact not in ServiceRequest.Impact.values:
        raise ValidationFailed("Choose a valid severity and service impact for the linked report.",
                               code="invalid_linked_report_details")
    prefix = "INC" if existing_sr.kind == "INCIDENT" else "SR"

    new_sr = ServiceRequest(
        organization=org,
        number=next_number(org, f"request.{existing_sr.kind.lower()}", prefix),
        kind=existing_sr.kind,
        title=title_clean,
        description=(description or "").strip(),
        severity=severity,
        service_impact=service_impact,
        impact_notes=(notes or "").strip()[:500],
        failure_category=(failure_category if failure_category is not None else existing_sr.failure_category),
        assigned_team=(assigned_team if assigned_team is not None else existing_sr.assigned_team),
        duplicate_of=existing_sr,
        asset=existing_sr.asset,
        site=existing_sr.site,
        status=RESOLVED,
        reported_by=reporter,
        occurred_at=timezone.now(),
    )
    new_sr.save()

    reason_text = f"Linked duplicate request {new_sr.number}: {title_clean}"
    if notes:
        reason_text += f". Notes: {notes}"
    _history(existing_sr, from_status=existing_sr.status, to_status=existing_sr.status,
             action="duplicate_linked", reason=reason_text[:500], actor=actor, source="manual")

    _history(new_sr, from_status="", to_status=RESOLVED,
             action="linked_to_existing", reason=f"Linked to duplicate {existing_sr.number}",
             actor=actor, source="manual")

    audit.record(
        "incident.duplicate_linked",
        actor=actor,
        organization=org,
        target=existing_sr,
        metadata={
            "existing_number": existing_sr.number,
            "linked_request_id": str(new_sr.pk),
            "linked_request_number": new_sr.number,
            "title": title_clean,
            "notes": notes,
        },
        request=request,
    )
    return new_sr


@transaction.atomic
def update_request(sr: ServiceRequest, *, actor, request=None, **changes) -> ServiceRequest:
    sr = ServiceRequest.objects.select_for_update().get(pk=sr.pk)
    if sr.status not in (NEW, TRIAGED):
        raise Conflict("Details can only be edited before the request is approved.", code="request_locked")
    unknown = set(changes) - _EDITABLE
    if unknown:
        raise ValidationFailed(f"Fields cannot be edited: {', '.join(sorted(unknown))}.", code="field_not_editable")
    before = audit.snapshot(sr, SNAPSHOT)
    if "title" in changes:
        sr.title = _clean_title(changes["title"])
    if "description" in changes:
        sr.description = (changes["description"] or "").strip()
    if "severity" in changes:
        if changes["severity"] not in ServiceRequest.Severity.values:
            raise ValidationFailed("Unknown severity.", code="invalid_severity")
        sr.severity = changes["severity"]
    if "service_impact" in changes:
        if changes["service_impact"] not in ServiceRequest.Impact.values:
            raise ValidationFailed("Unknown service impact.", code="invalid_impact")
        sr.service_impact = changes["service_impact"]
    if "impact_notes" in changes:
        sr.impact_notes = (changes["impact_notes"] or "").strip()[:500]
    if "failure_category" in changes:
        sr.failure_category = (changes["failure_category"] or "").strip()[:100]
    if "assigned_team" in changes:
        sr.assigned_team = (changes["assigned_team"] or "").strip()[:100]
    if "occurred_at" in changes:
        _check_time(changes["occurred_at"], "The time of the failure", max_past=_MAX_PAST_DAYS)
        sr.occurred_at = changes["occurred_at"]
    if "asset" in changes and changes["asset"]:
        new_asset = changes["asset"]
        if new_asset.organization_id != sr.organization_id:
            raise ValidationFailed("Asset belongs to a different organization.", code="cross_tenant_asset")
        if new_asset.status in ("RETIRED", "DISPOSED"):
            raise Conflict("Retired or disposed assets cannot have requests.", code="asset_terminal")
        sr.asset = new_asset
        sr.site = new_asset.site
    if "kind" in changes and changes["kind"]:
        if changes["kind"] not in ServiceRequest.Kind.values:
            raise ValidationFailed("Unknown request type.", code="invalid_kind")
        sr.kind = changes["kind"]
    sr.save()
    if "downtime_started_at" in changes:
        dt_started = changes["downtime_started_at"]
        dt = Downtime.objects.for_organization(sr.organization).filter(request=sr).first()
        if dt_started is not None:
            _write_downtime(sr, started_at=dt_started, ended_at=dt.ended_at if dt else None, actor=actor, request=request)
        elif dt and not dt.ended_at:
            dt.delete()
    after = audit.snapshot(sr, SNAPSHOT)
    if after != before and before.get("severity") != after.get("severity"):
        _sla().on_request_updated(sr)  # M11: a new severity re-targets the open SLA
    if after != before:
        _history(sr, from_status="", to_status=sr.status, action="request_updated",
                 reason="Request details updated", actor=actor, source="manual")
        audit.record("incident.updated", actor=actor, organization=sr.organization, target=sr, before=before,
                     after=after, request=request)
    return sr


# --- workflow ------------------------------------------------------------------------------------------------


def _apply(sr: ServiceRequest, action: str, *, reason: str, actor, source: str, request=None) -> ServiceRequest:
    sr = ServiceRequest.objects.select_for_update().get(pk=sr.pk)
    previous, new = REQUEST_STATUS.apply(sr, action)
    now = timezone.now()
    if action == "triage":
        sr.triaged_at = now
    elif action in ("approve", "reject"):
        sr.decided_at, sr.decision_reason = now, (reason or "")[:500]
    elif action == "resolve":
        sr.resolved_at = now
    elif action in ("confirm",):
        sr.confirmed_at = now
    elif action == "close":
        sr.closed_at = now
    elif action == "reopen":
        sr.resolved_at = sr.confirmed_at = None
        sr.decision_reason = (reason or "")[:500]
    sr.save()
    _history(sr, from_status=previous, to_status=new, action=action, reason=reason, actor=actor, source=source)
    audit.record("incident.status_changed", actor=actor, organization=sr.organization, target=sr,
                 before={"status": previous}, after={"status": new},
                 metadata={"action": action, "reason": reason or "", "source": source}, request=request)
    _sla().on_request_status_changed(sr, previous, new, actor=actor)  # M11 hook (never edits the request)
    return sr


@transaction.atomic
def transition(sr: ServiceRequest, *, action: str, reason: str = "", actor, request=None) -> ServiceRequest:
    """User-facing transitions (triage / approve / reject / confirm / reopen / close). The caller has verified the
    permission in ACTION_PERMISSIONS for the request's site; system actions are refused here."""
    if action not in ACTION_PERMISSIONS:
        raise ValidationFailed("This action is performed by the work order, not by hand.", code="system_action")
    if action == "close" and sr.status == ServiceRequest.Status.CLOSED:
        return sr
    reason = (reason or "").strip()
    if action in REASON_REQUIRED and len(reason) < 3:
        raise ValidationFailed("A reason is required.", code="reason_required")
    sr = _apply(sr, action, reason=reason, actor=actor, source="manual", request=request)
    _notify_reporter(sr, action, reason)
    return sr


def _notify_reporter(sr: ServiceRequest, action: str, reason: str):
    texts = {"approve": "was approved", "reject": f"was rejected: {reason}", "reopen": "was reopened for rework",
             "resolve": "has been resolved - please confirm", "triage": "was triaged"}
    if action not in texts:
        return
    from apps.notifications import services as notifications

    is_client = False
    if sr.reported_by:
        from apps.portal.models import PortalAccount
        from apps.rbac.models import MembershipRole
        if getattr(sr, "source", "") == "PORTAL":
            is_client = True
        elif PortalAccount.objects.filter(membership=sr.reported_by, is_enabled=True).exists():
            is_client = True
        elif MembershipRole.objects.filter(membership=sr.reported_by, role__system_key="client_requester").exists():
            is_client = True

    link = f"/app/portal/requests/{sr.pk}/" if is_client else f"/app/incidents/{sr.pk}/"
    notifications.notify(sr.organization, [sr.reported_by.user], title=f"{sr.number} {texts[action]}",
                         body=sr.title, link=link, source="incidents")


@transaction.atomic
def create_work_order_for_request(sr: ServiceRequest, *, actor, membership, request=None, **plan):
    """Convert an APPROVED request to one linked Draft work order, inheriting source data and evidence.

    The caller must hold ``work_order.create`` for the request's site. Optional planning values are passed through
    to M06; source-owned fields always come from the approved request.
    """
    from django.contrib.contenttypes.models import ContentType

    from apps.files.models import Attachment
    from apps.workorders import services as work_orders
    from apps.workorders.models import WorkOrder, WorkOrderEvidence

    sr = ServiceRequest.objects.select_related("asset", "site").select_for_update(of=("self",)).get(pk=sr.pk)
    if sr.duplicate_of_id is not None:
        raise Conflict("Cannot create a work order for a linked duplicate incident.", code="duplicate_incident_work_order")
    if sr.status != APPROVED:
        REQUEST_STATUS.get(sr.status, "link_work_order")  # raises invalid_transition with the usual envelope
    existing_wo = WorkOrder.objects.filter(
        models.Q(source_request=sr) |
        models.Q(source_id=sr.pk) |
        models.Q(organization=sr.organization, source_reference=sr.number,
                 source_type__in=(WorkOrder.SourceType.REQUEST, WorkOrder.SourceType.INCIDENT)),
    ).exclude(status__in=(WorkOrder.Status.CANCELLED, WorkOrder.Status.CLOSED)).first()
    if existing_wo:
        raise Conflict(f"A work order ({existing_wo.order_number}) already exists for this request.", code="duplicate_work_order")
    source_attachments = list(Attachment.objects.for_organization(sr.organization).filter(
        content_type=ContentType.objects.get_for_model(sr), object_id=str(sr.pk)))
    component = plan.pop("component", getattr(sr, "component", None))
    wo = work_orders.create_work_order(
        sr.organization, asset=sr.asset, actor=actor, membership=membership, request=request, source_request=sr,
        component=component,
        work_type=plan.pop("work_type", None), title=plan.pop("title", None) or sr.title,
        description=plan.pop("description", None) or sr.description,
        priority=plan.pop("priority", None) or _SEVERITY_TO_PRIORITY.get(sr.severity, "MEDIUM"), **plan)
    linked_ids = []
    for attachment in source_attachments:
        WorkOrderEvidence.objects.get_or_create(
            organization=sr.organization, work_order=wo, attachment=attachment,
            defaults={"linked_by": actor},
        )
        linked_ids.append(str(attachment.pk))
    audit.record(
        "work_order.converted_from_service_request", actor=actor, organization=sr.organization, target=wo,
        metadata={
            "service_request_id": str(sr.pk), "service_request_number": sr.number,
            "title": sr.title, "description": sr.description, "site_id": str(sr.site_id),
            "asset_id": str(sr.asset_id), "component_id": str(component.pk if component else ""),
            "severity": sr.severity, "priority": _SEVERITY_TO_PRIORITY[sr.severity],
            "service_impact": sr.service_impact, "attachment_ids": linked_ids,
            "attachment_count": len(linked_ids), "status": WorkOrder.Status.DRAFT,
        }, request=request,
    )
    _apply(sr, "link_work_order", reason=wo.order_number, actor=actor, source="manual", request=request)
    return wo


# --- hooks called by the work-order lifecycle (M06) --------------------------------------------------------------------


@transaction.atomic
def on_work_order_started(sr: ServiceRequest, *, actor, request=None):
    if sr.status == WORK_ORDER_CREATED:
        _apply(sr, "start_service", reason="Work started", actor=actor, source="work_order", request=request)


@transaction.atomic
def on_work_order_completed(sr: ServiceRequest, *, actor, request=None):
    if sr.status == IN_SERVICE:
        sr = _apply(sr, "resolve", reason="Work completed", actor=actor, source="work_order", request=request)
        _end_open_downtime(sr, actor=actor, source="work_order", request=request)
        _notify_reporter(sr, "resolve", "")


@transaction.atomic
def on_work_order_reworked(sr: ServiceRequest, *, actor, request=None):
    if sr.status == RESOLVED:
        _apply(sr, "resume_service", reason="Returned for rework", actor=actor, source="work_order", request=request)


@transaction.atomic
def on_work_order_cancelled(sr: ServiceRequest, *, actor, request=None):
    if sr.status == WORK_ORDER_CREATED:
        _apply(sr, "work_order_cancelled", reason="Work order cancelled", actor=actor, source="work_order",
               request=request)


@transaction.atomic
def on_work_order_closed(sr: ServiceRequest, *, actor, request=None):
    """Called when an associated work order is closed. If client has confirmed, closes request."""
    if sr.status == "CONFIRMED":
        from apps.portal import services as portal_services
        blockers = portal_services.get_request_closure_blockers(sr)
        if not blockers:
            _apply(sr, "close", reason="Linked work order closed and client confirmation present", actor=actor, source="work_order", request=request)
            _notify_reporter(sr, "close", "")


_WORK_ORDER_ACTIVITY_MAP = {
    "planned": ("work_order_planned", "Work order planned"),
    "assigned": ("work_order_assigned", "Technician assigned"),
    "reassigned": ("work_order_reassigned", "Technician reassigned"),
    "rescheduled": ("work_order_rescheduled", "Work order rescheduled"),
    "dispatched": ("work_order_dispatched", "Work order dispatched"),
    "held": ("work_order_paused", "Work order paused (On Hold)"),
    "resumed": ("work_order_resumed", "Work order resumed"),
    "submitted_for_review": ("work_order_review", "Submitted for supervisor review"),
    "work_update": ("work_order_update", "Work update recorded"),
    "updated": ("work_order_updated", "Work order updated"),
    "labor_recorded": ("work_order_labor", "Labor recorded"),
    "material_recorded": ("work_order_material", "Material recorded"),
    "evidence_added": ("work_order_evidence", "Evidence attached"),
    "provisional_checklist_updated": ("work_order_checklist", "Checklist notes updated"),
    "checklist_reference_registered": ("work_order_checklist", "Checklist reference registered"),
}


def on_work_order_activity(
    sr: ServiceRequest,
    *,
    work_order,
    action: str,
    from_status: str = "",
    to_status: str = "",
    notes: str = "",
    metadata=None,
    actor=None,
):
    """Record every linked work-order activity/status update into ServiceRequestHistory."""
    mapped_action, default_label = _WORK_ORDER_ACTIVITY_MAP.get(
        action, (f"work_order_{action}"[:30], action.replace("_", " ").title())
    )
    meta = metadata or {}
    wo_num = getattr(work_order, "order_number", "") or "Work order"
    clean_notes = (notes or "").strip()

    if action == "held":
        detail = f"{wo_num} paused: {clean_notes}" if clean_notes else f"{wo_num} paused (On Hold)"
    elif action == "resumed":
        detail = f"{wo_num} resumed"
    elif action in ("assigned", "reassigned") and getattr(work_order, "assigned_to_id", None):
        tech_name = work_order.assigned_to.user.display_name
        prefix = "Reassigned" if action == "reassigned" else "Assigned"
        detail = f"{wo_num}: {prefix} to {tech_name}"
        if clean_notes:
            detail = f"{detail} ({clean_notes})"
    elif action == "labor_recorded" and meta.get("hours"):
        detail = f"{wo_num}: {meta['hours']}h labor recorded"
    elif clean_notes:
        detail = f"{wo_num}: {clean_notes}"
    else:
        detail = f"{wo_num}: {default_label}"

    effective_to = (to_status or getattr(work_order, "status", "") or sr.status)[:20]
    effective_from = from_status[:20] if (from_status and from_status != effective_to) else ""
    _history(
        sr,
        from_status=effective_from,
        to_status=effective_to,
        action=mapped_action[:30],
        reason=detail[:500],
        actor=actor,
        source="work_order",
    )


# --- downtime ------------------------------------------------------------------------------------------------


def _write_downtime(sr, *, started_at, ended_at, actor, request, source="manual") -> Downtime:
    if started_at is None:
        raise ValidationFailed("The downtime start is required.", code="downtime_start_required")
    _check_time(started_at, "The downtime start")
    _check_time(ended_at, "The downtime end")
    if ended_at is not None and ended_at < started_at:
        raise ValidationFailed("The downtime end cannot be before its start.", code="downtime_end_before_start")
    dt = Downtime.objects.for_organization(sr.organization).filter(request=sr).first()
    fields = ["started_at", "ended_at"]
    if dt is None:
        dt = Downtime(organization=sr.organization, request=sr, asset=sr.asset, started_at=started_at,
                      ended_at=ended_at, recorded_by=actor, ended_by=actor if ended_at else None,
                      end_source=source if ended_at else "")
        dt.save()
        audit.record("incident.downtime_recorded", actor=actor, organization=sr.organization, target=sr,
                     after=audit.snapshot(dt, fields), request=request)
    else:
        before = audit.snapshot(dt, fields)
        dt.started_at, dt.ended_at = started_at, ended_at
        if ended_at:
            dt.ended_by, dt.end_source = actor, source
        else:
            dt.ended_by, dt.end_source = None, ""
        dt.save()
        audit.record("incident.downtime_updated", actor=actor, organization=sr.organization, target=sr,
                     before=before, after=audit.snapshot(dt, fields), request=request)
    return dt


@transaction.atomic
def set_downtime(sr: ServiceRequest, *, started_at, ended_at=None, actor, request=None) -> Downtime:
    sr = ServiceRequest.objects.select_for_update().get(pk=sr.pk)
    if sr.status in (REJECTED, CLOSED):
        raise Conflict("Downtime of a rejected or closed request can no longer be changed.", code="request_locked")
    return _write_downtime(sr, started_at=started_at, ended_at=ended_at, actor=actor, request=request)


def _end_open_downtime(sr, *, actor, source, request):
    dt = Downtime.objects.for_organization(sr.organization).filter(request=sr, ended_at__isnull=True).first()
    if dt is not None:
        _write_downtime(sr, started_at=dt.started_at, ended_at=max(timezone.now(), dt.started_at), actor=actor,
                        request=request, source=source)


# --- evidence ------------------------------------------------------------------------------------------------


@transaction.atomic
def add_evidence(sr: ServiceRequest, uploaded, *, description: str = "", actor, request=None):
    if sr.status in (REJECTED, CLOSED):
        raise Conflict("Evidence cannot be added to a rejected or closed request.", code="request_locked")
    att = files.attach(uploaded, target=sr, organization=sr.organization, user=actor, description=description,
                       read_permission="incident.view", request=request)
    audit.record("incident.evidence_added", actor=actor, organization=sr.organization, target=sr,
                 metadata={"file": att.original_name, "attachment": str(att.pk)}, request=request)
    return att


# --- comments & communication thread -------------------------------------------------------------------------


def _notify_comment(sr: ServiceRequest, comment: ServiceRequestComment, *, actor):
    """Notifies relevant participants of a new comment without duplicate alerts."""
    from apps.notifications import services as notifications
    from apps.ui.utils import is_client_membership

    recipients = set()
    # If it is a client-visible comment
    if not comment.is_internal:
        if sr.reported_by and sr.reported_by.user_id:
            recipients.add(sr.reported_by.user)
    else:
        # If internal staff note, only notify reporter if reporter is internal staff
        if sr.reported_by and sr.reported_by.user_id and not is_client_membership(sr.reported_by):
            recipients.add(sr.reported_by.user)

    # If linked work order has assigned technician, notify them
    wo = sr.linked_work_order
    if wo and getattr(wo, "assigned_to", None) and getattr(wo.assigned_to, "user", None):
        recipients.add(wo.assigned_to.user)

    # Exclude actor themselves
    actor_id = getattr(actor, "pk", getattr(actor, "id", None))
    recipients = [u for u in recipients if str(getattr(u, "pk", getattr(u, "id", None))) != str(actor_id)]

    for user in recipients:
        from apps.tenancy.models import Membership
        m = Membership.objects.for_organization(sr.organization).filter(
            user=user, status=Membership.Status.ACTIVE
        ).first()
        if not m:
            continue
        is_client = is_client_membership(m)
        link = f"/app/portal/requests/{sr.pk}/" if is_client else f"/app/incidents/{sr.pk}/?tab=comments"
        note_type = "internal note" if comment.is_internal else "comment"
        notifications.notify(
            sr.organization,
            [user],
            title=f"New {note_type} on {sr.number}",
            body=comment.body[:160],
            link=link,
            source="incident.comment_added",
        )


@transaction.atomic
def add_comment(
    sr: ServiceRequest,
    *,
    body: str,
    actor,
    membership=None,
    is_internal: bool = False,
    request=None,
) -> ServiceRequestComment:
    """Adds a client-visible comment or an internal staff note to a service request."""
    import html

    from apps.core.exceptions import ValidationFailed
    from apps.ui.utils import is_client_membership

    if body is not None and not isinstance(body, str):
        raise ValidationFailed("Comment message must be a string.", code="invalid_comment")
    body = (body or "").strip()
    if not body:
        raise ValidationFailed("Comment message cannot be empty.", code="empty_comment")
    if len(body) > 5000:
        raise ValidationFailed("Comment message cannot exceed 5,000 characters.", code="comment_too_long")

    # Sanitize: body is stored as clean text; escape raw HTML characters to prevent XSS injection
    sanitized_body = html.escape(body)

    # Permission check for internal notes: Clients are strictly forbidden from creating internal notes
    is_client = bool(membership and is_client_membership(membership))
    if is_client and is_internal:
        raise ValidationFailed("Clients cannot create internal staff notes.", code="client_internal_note_forbidden")

    # Author display name snapshot
    author_name = ""
    if actor and getattr(actor, "is_authenticated", False):
        author_name = getattr(actor, "display_name", None) or getattr(actor, "get_full_name", lambda: None)() or getattr(actor, "email", "")
    elif membership and getattr(membership, "user", None):
        author_name = getattr(membership.user, "display_name", None) or getattr(membership.user, "get_full_name", lambda: None)() or getattr(membership.user, "email", "")

    comment = ServiceRequestComment(
        organization=sr.organization,
        request=sr,
        author=actor if (actor and getattr(actor, "is_authenticated", False)) else None,
        author_membership=membership,
        author_name=author_name or "Anonymous",
        body=sanitized_body,
        is_internal=is_internal,
    )
    comment.save()

    audit.record(
        "incident.comment_added",
        actor=actor,
        organization=sr.organization,
        target=sr,
        metadata={
            "comment_id": str(comment.pk),
            "is_internal": is_internal,
            "snippet": sanitized_body[:60],
        },
        request=request,
    )

    _notify_comment(sr, comment, actor=actor)
    return comment


@transaction.atomic
def delete_comment(org, comment_id, *, actor, membership, request=None):
    """Deletes a comment if authorized (author or supervisor/manager/admin)."""
    from apps.core.exceptions import NotFound, PermissionDenied
    from apps.rbac import services as rbac
    from apps.ui.utils import is_client_membership

    comment = ServiceRequestComment.objects.for_organization(org).filter(pk=comment_id).first()
    if not comment:
        raise NotFound("Comment not found.", code="comment_not_found")

    actor_id = getattr(actor, "pk", getattr(actor, "id", None))
    is_author = comment.author_id and str(comment.author_id) == str(actor_id)
    is_staff = not is_client_membership(membership)

    has_manage_perm = is_staff and (
        rbac.has_permission_anywhere(membership, "incident.update")
        or rbac.has_permission_anywhere(membership, "incident.manage")
        or rbac.has_permission_anywhere(membership, "incident.delete")
        or membership.membership_roles.filter(role__system_key__in=("owner", "admin", "service_manager")).exists()
    )

    if not is_author and not has_manage_perm:
        raise PermissionDenied("You do not have permission to delete this comment.", code="permission_denied")

    if not is_staff and comment.is_internal:
        raise PermissionDenied("Clients cannot delete internal notes.", code="permission_denied")

    sr = comment.request
    comment.delete()

    audit.record(
        "incident.comment_deleted",
        actor=actor,
        organization=org,
        target=sr,
        metadata={"comment_id": str(comment_id)},
        request=request,
    )
