"""M06 boundary for the future M08 Checklist Engine integration.

References are opaque M08 identifiers (UUIDs or stable external codes); M06 does
not own checklist templates, questions, answers, versions, or scoring.
"""
from dataclasses import dataclass

from django.utils import timezone

NOT_REQUIRED = "NOT_REQUIRED"
PENDING = "PENDING"
IN_PROGRESS = "IN_PROGRESS"
COMPLETED = "COMPLETED"
FAILED = "FAILED"

# Work-type policy is M06 configuration until it is supplied by M08.
WORK_TYPE_REQUIREMENTS = {
    "CORRECTIVE": (True, "M08-WO-CORRECTIVE"),
    "PREVENTIVE": (True, "M08-WO-PREVENTIVE"),
    "EMERGENCY": (True, "M08-WO-EMERGENCY"),
    "INSPECTION": (True, "M08-WO-INSPECTION"),
    "INSTALLATION": (True, "M08-WO-INSTALLATION"),
}
REQUIRED_EVIDENCE_PROFILES = {
    "CORRECTIVE": "M06-EVIDENCE-CORRECTIVE",
    "INSTALLATION": "M06-EVIDENCE-INSTALLATION",
}


def configure_requirement(work_order, work_type=None):
    """Set reference metadata only; never create M08 records or answers."""
    kind = work_type or work_order.work_type
    required, template_ref = WORK_TYPE_REQUIREMENTS.get(kind, (False, ""))
    if work_order.checklist_template_ref and work_order.checklist_template_ref != template_ref:
        work_order.checklist_instance_ref = ""
        work_order.checklist_completed_at = None
        work_order.checklist_validated_at = None
        work_order.checklist_status = PENDING if required else NOT_REQUIRED
        work_order.checklist_validation_state = PENDING if required else NOT_REQUIRED
    work_order.checklist_required = required
    work_order.checklist_template_ref = template_ref
    if required:
        if work_order.checklist_status in ("", NOT_REQUIRED):
            work_order.checklist_status = PENDING
        if work_order.checklist_validation_state in ("", NOT_REQUIRED):
            work_order.checklist_validation_state = PENDING
    else:
        work_order.checklist_status = NOT_REQUIRED
        work_order.checklist_validation_state = NOT_REQUIRED
        work_order.checklist_instance_ref = ""
        work_order.checklist_completed_at = None
        work_order.checklist_validated_at = None


@dataclass(frozen=True)
class ChecklistResult:
    required: bool
    status: str
    is_valid: bool
    missing_items: tuple = ()
    unresolved_exceptions: tuple = ()
    message: str = ""

    def as_dict(self):
        return {
            "required": self.required,
            "status": self.status,
            "is_valid": self.is_valid,
            "missing_items": list(self.missing_items),
            "unresolved_exceptions": list(self.unresolved_exceptions),
            "message": self.message,
        }


def get_checklist_requirement(work_order):
    return {"required": work_order.checklist_required,
            "requires_checklist": work_order.checklist_required,
            "template_ref": work_order.checklist_template_ref,
            "required_evidence_profile": REQUIRED_EVIDENCE_PROFILES.get(work_order.work_type, "")}


def create_checklist_reference(work_order):
    """Ensure M06 metadata is set; instance refs are assigned only by M08 later."""
    configure_requirement(work_order)
    if work_order.checklist_required and not work_order.checklist_instance_ref:
        work_order.checklist_status = PENDING
        work_order.checklist_validation_state = PENDING
    return get_checklist_status(work_order)


def get_checklist_status(work_order):
    if not work_order.checklist_required:
        return ChecklistResult(False, NOT_REQUIRED, True, message="No checklist is required.")
    # 1. Direct provider result (for external providers and boundary mock tests)
    if (work_order.checklist_status == COMPLETED and work_order.checklist_instance_ref
            and work_order.checklist_validation_state == "VALID"):
        return ChecklistResult(True, COMPLETED, True, message="Checklist validated.")

    # 2. Check persisted M08 checklist engine if templates or inspections exist for this org
    try:
        from apps.checklists.models import ChecklistTemplate, Inspection
        from apps.checklists.services import checklist_blockers as m08_checklist_blockers

        has_m08 = (
            Inspection.objects.for_organization(work_order.organization).filter(work_order=work_order).exists()
            or ChecklistTemplate.objects.for_organization(work_order.organization).exists()
        )
        if has_m08:
            insp = Inspection.objects.for_organization(work_order.organization).filter(
                work_order=work_order
            ).select_related("template").order_by("-started_at").first()

            if insp:
                if not work_order.checklist_instance_ref:
                    work_order.checklist_instance_ref = str(insp.pk)
                if insp.status == COMPLETED:
                    blockers = m08_checklist_blockers(work_order)
                    if not blockers:
                        if work_order.checklist_status != COMPLETED or work_order.checklist_validation_state != "VALID":
                            work_order.checklist_status = COMPLETED
                            work_order.checklist_validation_state = "VALID"
                            work_order.checklist_completed_at = insp.completed_at
                            work_order.checklist_validated_at = timezone.now()
                            work_order.save(update_fields=["checklist_instance_ref", "checklist_status",
                                                           "checklist_validation_state", "checklist_completed_at",
                                                           "checklist_validated_at", "updated_at"])
                        return ChecklistResult(True, COMPLETED, True, message="Checklist validated.")
                    else:
                        return ChecklistResult(True, FAILED, False, message="Checklist has unresolved issues: " + "; ".join(blockers))
                elif insp.status == IN_PROGRESS:
                    if work_order.checklist_status != IN_PROGRESS:
                        work_order.checklist_status = IN_PROGRESS
                        work_order.save(update_fields=["checklist_instance_ref", "checklist_status", "updated_at"])
                    return ChecklistResult(True, IN_PROGRESS, False, message="Checklist completion is required before completing this work order.")
            else:
                blockers = m08_checklist_blockers(work_order)
                if not blockers:
                    return ChecklistResult(False, NOT_REQUIRED, True, message="No checklist is required.")
                return ChecklistResult(True, PENDING, False, message="Checklist completion is required before completing this work order.")
    except Exception:
        pass

    # 3. Default fallback for M06 boundary (when no M08 templates or inspections exist)
    status = work_order.checklist_status if work_order.checklist_status in {
        PENDING, IN_PROGRESS, FAILED, COMPLETED} else PENDING
    return ChecklistResult(True, status, False,
        message="Checklist completion is required before completing this work order.")


def validate_for_completion(work_order):
    result = get_checklist_status(work_order)
    if not result.is_valid:
        from apps.core.exceptions import Conflict
        raise Conflict(result.message, code="checklist_incomplete")
    return result


def validate_for_closure(work_order):
    return validate_for_completion(work_order)


def _format_summary(work_order, result: ChecklistResult, *, instance_ref: str | None = None,
                    validation_state: str | None = None) -> dict:
    return result.as_dict() | {
        "template_ref": work_order.checklist_template_ref,
        "instance_ref": work_order.checklist_instance_ref if instance_ref is None else instance_ref,
        "validation_state": work_order.checklist_validation_state if validation_state is None else validation_state,
        "integration_status": ("Checklist Engine integrated." if result.is_valid
                               else "Checklist Engine integration pending."),
        "provisional_only": bool(work_order.provisional_checklist),
        "provisional_message": ("Provisional checklist only — not valid as completion evidence."
                                if work_order.provisional_checklist else ""),
    }


def get_checklist_summary(work_order):
    result = get_checklist_status(work_order)
    return _format_summary(work_order, result)


def _get_cached_org_templates(org):
    """Return ChecklistTemplate lightweight descriptors, Redis-cached per org version when enabled."""
    from types import SimpleNamespace

    from django.core.cache import cache

    from apps.checklists.models import ChecklistTemplate
    from apps.core import read_cache
    from apps.rbac import cache as rbac_cache

    def _query():
        return list(
            ChecklistTemplate.objects.for_organization(org).only(
                "id", "key", "name", "status", "is_required", "work_type"
            )
        )

    if not read_cache.is_enabled() or getattr(org, "pk", None) is None:
        return _query()

    ver = read_cache.get_org_biz_version(org.pk)
    cache_key = f"rc:wo_tpl:{org.pk}:v{ver}"
    try:
        rows = cache.get(cache_key)
    except Exception:
        rows = None
    if isinstance(rows, list):
        return [
            SimpleNamespace(id=r[0], pk=r[0], key=r[1], name=r[2], status=r[3], is_required=r[4], work_type=r[5])
            for r in rows
        ]

    templates = _query()
    if rbac_cache.can_populate_shared_cache():
        try:
            payload = [(t.id, t.key, t.name, t.status, t.is_required, t.work_type) for t in templates]
            cache.set(cache_key, payload, timeout=read_cache.get_ttl())
        except Exception:
            pass
    return templates


def get_checklist_summaries(org, work_orders) -> dict:
    """Batch read-only checklist summaries for a page of work orders in O(1) queries (zero writes)."""
    from collections import defaultdict
    from uuid import UUID

    from django.apps import apps

    wos = list(work_orders)
    if not wos:
        return {}

    out = {}
    unresolved = []
    for wo in wos:
        if not wo.checklist_required:
            out[wo.pk] = _format_summary(
                wo, ChecklistResult(False, NOT_REQUIRED, True, message="No checklist is required.")
            )
        elif (
            wo.checklist_status == COMPLETED
            and wo.checklist_instance_ref
            and wo.checklist_validation_state == "VALID"
        ):
            out[wo.pk] = _format_summary(
                wo, ChecklistResult(True, COMPLETED, True, message="Checklist validated.")
            )
        else:
            unresolved.append(wo)

    if not unresolved:
        return out

    m08_handled: set = set()
    instance_refs: dict = {}
    try:
        if apps.is_installed("apps.checklists"):
            from apps.checklists.models import Inspection
            from apps.checklists.workflow import ACTIVE

            unresolved_ids = [wo.pk for wo in unresolved]
            org_templates = _get_cached_org_templates(org)
            active_templates = [t for t in org_templates if t.status == ACTIVE]
            inspections_by_wo = defaultdict(list)
            if org_templates:
                for insp in (
                    Inspection.objects.for_organization(org)
                    .filter(work_order_id__in=unresolved_ids)
                    .select_related("template")
                    .only(
                        "id",
                        "work_order_id",
                        "status",
                        "started_at",
                        "template__id",
                        "template__key",
                        "template__name",
                        "template__is_required",
                        "template__status",
                    )
                    .order_by("-started_at")
                ):
                    inspections_by_wo[insp.work_order_id].append(insp)

            pm_wos = [w for w in unresolved if getattr(w, "source_type", "") in ("PREVENTIVE_MAINTENANCE", "PM")]
            pm_keys = {}
            if pm_wos and active_templates and apps.is_installed("apps.maintenance"):
                from apps.maintenance.models import MaintenanceCycle

                raw_pm = dict(
                    MaintenanceCycle.objects.for_organization(org)
                    .filter(work_order__in=pm_wos)
                    .exclude(schedule__plan__checklist_key="")
                    .values_list("work_order_id", "schedule__plan__checklist_key")
                )
                for wo_id, raw_key in raw_pm.items():
                    try:
                        pm_keys[wo_id] = str(UUID(str(raw_key)))
                    except (ValueError, TypeError, AttributeError):
                        continue

            has_org_templates = bool(org_templates)
            for wo in unresolved:
                wo_insps = inspections_by_wo.get(wo.pk, [])
                if not wo_insps and not has_org_templates:
                    continue
                pm_key = pm_keys.get(wo.pk)
                req_templates = [
                    t for t in active_templates
                    if (t.is_required and t.work_type in ("", wo.work_type))
                    or (pm_key and str(t.key) == pm_key)
                ]
                blockers = []
                for t in req_templates:
                    done = [i for i in wo_insps if i.template.key == t.key and i.status == COMPLETED]
                    if not done:
                        running = [i for i in wo_insps if i.template.key == t.key]
                        blockers.append(
                            f"Required checklist '{t.name}' is not completed."
                            if running
                            else f"Required checklist '{t.name}' has not been started."
                        )
                for i in wo_insps:
                    if i.status != COMPLETED and i.template.is_required and i.template.status != ACTIVE:
                        blockers.append(f"Required checklist '{i.template.name}' is not completed.")
                blockers = list(dict.fromkeys(blockers))

                insp = wo_insps[0] if wo_insps else None
                if insp:
                    instance_refs[wo.pk] = wo.checklist_instance_ref or str(insp.pk)
                    if insp.status == COMPLETED:
                        if not blockers:
                            res = ChecklistResult(True, COMPLETED, True, message="Checklist validated.")
                            out[wo.pk] = _format_summary(
                                wo, res, instance_ref=instance_refs[wo.pk], validation_state="VALID"
                            )
                        else:
                            res = ChecklistResult(
                                True, FAILED, False,
                                message="Checklist has unresolved issues: " + "; ".join(blockers),
                            )
                            out[wo.pk] = _format_summary(wo, res, instance_ref=instance_refs[wo.pk])
                        m08_handled.add(wo.pk)
                    elif insp.status == IN_PROGRESS:
                        res = ChecklistResult(
                            True, IN_PROGRESS, False,
                            message="Checklist completion is required before completing this work order.",
                        )
                        out[wo.pk] = _format_summary(wo, res, instance_ref=instance_refs[wo.pk])
                        m08_handled.add(wo.pk)
                else:
                    if not blockers:
                        res = ChecklistResult(False, NOT_REQUIRED, True, message="No checklist is required.")
                    else:
                        res = ChecklistResult(
                            True, PENDING, False,
                            message="Checklist completion is required before completing this work order.",
                        )
                    out[wo.pk] = _format_summary(wo, res)
                    m08_handled.add(wo.pk)
    except Exception:
        pass

    for wo in unresolved:
        if wo.pk in m08_handled:
            continue
        st = wo.checklist_status if wo.checklist_status in {PENDING, IN_PROGRESS, FAILED, COMPLETED} else PENDING
        res = ChecklistResult(
            True, st, False,
            message="Checklist completion is required before completing this work order.",
        )
        out[wo.pk] = _format_summary(wo, res, instance_ref=instance_refs.get(wo.pk))

    return out


def record_external_validation(work_order, *, status, validation_state, completed_at=None):
    """Narrow callback used by a future M08 provider; does not persist itself."""
    if status not in {PENDING, IN_PROGRESS, COMPLETED, FAILED}:
        raise ValueError("Unsupported checklist status from provider.")
    if validation_state not in {"PENDING", "VALID", "INVALID"}:
        raise ValueError("Unsupported checklist validation state from provider.")
    if status == COMPLETED and (validation_state != "VALID" or not work_order.checklist_instance_ref):
        raise ValueError("A completed checklist must include a valid provider reference.")
    work_order.checklist_status = status
    work_order.checklist_validation_state = validation_state
    work_order.checklist_validated_at = timezone.now()
    work_order.checklist_completed_at = completed_at
