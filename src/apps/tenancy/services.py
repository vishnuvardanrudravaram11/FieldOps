"""Organization + membership lifecycle (service layer: validation, transactions, audit)."""
from __future__ import annotations

import logging
import re
import uuid
import zoneinfo

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from psycopg import sql

from apps.audit import services as audit
from apps.core.exceptions import Conflict, NotFound, PermissionDenied, ValidationFailed
from apps.rbac import cache as rbac_cache
from apps.rbac import services as rbac
from apps.rbac.models import Role

from .models import Membership, Organization

User = get_user_model()
_logger = logging.getLogger(__name__)
_ORG_FIELDS = ["name", "legal_name", "timezone", "country", "contact_email", "contact_phone", "address"]


def _sync_client_portal_account(org, membership: Membership, assignments: list, full_name: str = "") -> None:
    """Provision/enable PortalAccount for client memberships and bulk-grant active assets in scope."""
    try:
        with transaction.atomic():
            from apps.assets.models import Asset
            from apps.portal.models import PortalAccount, PortalAssetGrant

            portal_acc, _ = PortalAccount.objects.unscoped().get_or_create(
                organization=org,
                membership=membership,
                defaults={
                    "company_name": full_name or membership.user.full_name or org.name,
                    "is_enabled": True,
                    "auto_grant_assets": True,
                },
            )
            if not portal_acc.auto_grant_assets:
                portal_acc.auto_grant_assets = True
                portal_acc.save(update_fields=["auto_grant_assets", "updated_at"])

            assets_qs = Asset.objects.for_organization(org).exclude(status__in=["RETIRED", "DISPOSED"])
            site_ids = [s.pk for _, s in assignments if s is not None]
            if site_ids:
                assets_qs = assets_qs.filter(site_id__in=site_ids)

            target_ids = list(assets_qs.values_list("id", flat=True))
            if not target_ids:
                return
            existing_ids = set(
                PortalAssetGrant.objects.unscoped()
                .filter(portal_account=portal_acc, asset_id__in=target_ids)
                .values_list("asset_id", flat=True)
            )
            missing_grants = [
                PortalAssetGrant(organization=org, portal_account=portal_acc, asset_id=aid)
                for aid in target_ids
                if aid not in existing_ids
            ]
            if missing_grants:
                PortalAssetGrant.objects.bulk_create(missing_grants, batch_size=500, ignore_conflicts=True)
    except Exception:
        _logger.warning("Failed syncing client portal grants for membership %s", membership.pk, exc_info=True)


def _check_email(email: str) -> str:
    from apps.ui.forms import validate_strict_email
    try:
        email = validate_strict_email(email)
    except ValidationError as exc:
        raise ValidationFailed(str(exc.message if hasattr(exc, "message") else exc), details={"email": email}) from exc
    return email


def _check_timezone(tz: str):
    try:
        zoneinfo.ZoneInfo(tz)
    except Exception as exc:
        raise ValidationFailed(f"Unknown timezone '{tz}'.") from exc


# --- organizations (platform level) ---------------------------------------------------------


@transaction.atomic
def create_organization(*, name, owner_email, owner_name, actor=None, slug=None, timezone_name="UTC",
                        country="", contact_email="", request=None, owner_password=None) -> tuple[Organization, Membership]:
    """Enterprise onboarding: creates the org, seeds system roles, invites the initial Owner."""
    if actor is not None and not (actor.is_superuser or actor.is_staff or getattr(actor, "is_platform_admin", False)):
        raise PermissionDenied("Only administrators can create organizations.")
    name = (name or "").strip()
    if len(name) < 2:
        raise ValidationFailed("Organization name is required.")
    _check_timezone(timezone_name)
    owner_email = _check_email(owner_email)
    slug = (slug or Organization.make_slug(name)).strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,58}[a-z0-9]", slug):
        raise ValidationFailed("Slug must be 3-60 chars: lowercase letters, digits and hyphens.")
    try:
        with transaction.atomic():
            org = Organization.objects.create(
                name=name, slug=slug, timezone=timezone_name, country=country.upper()[:2],
                contact_email=contact_email, created_by=actor,
            )
    except IntegrityError as exc:
        raise Conflict("An organization with this name or slug already exists.", code="duplicate_organization") from exc
    roles = rbac.seed_system_roles(org)
    audit.record("organization.created", actor=actor, organization=org, target=org,
                 after=audit.snapshot(org, _ORG_FIELDS + ["slug", "status"]), request=request)
    membership = _invite(org, email=owner_email, full_name=owner_name, roles=[roles["owner"]],
                         invited_by=actor, request=request, system=True, password=owner_password)
    return org, membership


@transaction.atomic
def set_organization_status(org: Organization, *, active: bool, actor=None, reason: str = "", request=None):
    if actor is not None and not (actor.is_superuser or actor.is_staff or getattr(actor, "is_platform_admin", False)):
        raise PermissionDenied("Only administrators can change organization status.")
    target = Organization.Status.ACTIVE if active else Organization.Status.SUSPENDED
    if org.status == target:
        raise Conflict(f"Organization is already {target.lower()}.", code="no_change")
    if not active and not reason.strip():
        raise ValidationFailed("A reason is required to suspend an organization.")
    before = {"status": org.status, "suspended_reason": org.suspended_reason}
    org.status = target
    org.suspended_reason = "" if active else reason.strip()[:300]
    org.save(update_fields=["status", "suspended_reason", "updated_at"])
    user_ids = list(Membership.objects.filter(organization=org).values_list("user_id", flat=True))
    if active:
        Membership.objects.filter(organization=org, status=Membership.Status.SUSPENDED).update(
            status=Membership.Status.ACTIVE
        )
    else:
        Membership.objects.filter(organization=org, status=Membership.Status.ACTIVE).update(
            status=Membership.Status.SUSPENDED
        )
    rbac_cache.invalidate_org_tenancy(org.pk, user_ids=user_ids)
    audit.record("organization.activated" if active else "organization.suspended", actor=actor,
                 organization=org, target=org, before=before,
                 after={"status": org.status, "suspended_reason": org.suspended_reason}, request=request)


@transaction.atomic
def update_organization(org: Organization, *, actor, request=None, **changes) -> Organization:
    allowed = {k: v for k, v in changes.items() if k in _ORG_FIELDS}
    if "name" in allowed and len(allowed["name"].strip()) < 2:
        raise ValidationFailed("Organization name is required.")
    if "timezone" in allowed:
        _check_timezone(allowed["timezone"])
    before = audit.snapshot(org, _ORG_FIELDS)
    for k, v in allowed.items():
        setattr(org, k, v.strip() if isinstance(v, str) else v)
    try:
        with transaction.atomic():
            org.save()
    except IntegrityError as exc:
        raise Conflict("An organization with this name already exists.", code="duplicate_organization") from exc
    audit.record("organization.updated", actor=actor, organization=org, target=org, before=before,
                 after=audit.snapshot(org, _ORG_FIELDS), request=request)
    return org


def schedule_organization_deletion(org: Organization, *, days: int, reason: str, actor, request=None) -> Organization:
    """Platform Admin schedules an organization for deletion after `days` days."""
    if actor is not None and not (actor.is_superuser or actor.is_staff or getattr(actor, "is_platform_admin", False)):
        raise PermissionDenied("Only platform administrators can schedule organization deletions.")

    try:
        days = int(days)
    except (TypeError, ValueError):
        days = 0

    if days < 1:
        raise ValidationFailed("Grace period must be at least 1 day.")

    reason = (reason or "").strip()
    if not reason:
        raise ValidationFailed("A reason for scheduling deletion is required.")

    from datetime import timedelta
    now = timezone.now()
    scheduled_at = now + timedelta(days=days)

    before = {
        "deletion_scheduled_at": str(org.deletion_scheduled_at) if org.deletion_scheduled_at else None,
        "deletion_reason": org.deletion_reason,
        "deletion_grace_days": org.deletion_grace_days,
    }

    org.deletion_scheduled_at = scheduled_at
    org.deletion_reason = reason[:500]
    org.deletion_grace_days = days
    org.deletion_requested_by = actor
    org.save(update_fields=["deletion_scheduled_at", "deletion_reason", "deletion_grace_days", "deletion_requested_by", "updated_at"])

    audit.record(
        "organization.deletion_scheduled",
        actor=actor,
        organization=org,
        target=org,
        target_repr=f"Organization {org.name} ({org.pk})",
        before=before,
        after={
            "deletion_scheduled_at": str(scheduled_at),
            "deletion_reason": org.deletion_reason,
            "deletion_grace_days": days,
        },
        request=request,
    )
    return org


def cancel_organization_deletion(org: Organization, *, actor, request=None) -> Organization:
    """Platform Admin cancels a scheduled organization deletion."""
    if actor is not None and not (actor.is_superuser or actor.is_staff or getattr(actor, "is_platform_admin", False)):
        raise PermissionDenied("Only platform administrators can cancel scheduled deletions.")

    if not org.deletion_scheduled_at:
        raise Conflict("This organization does not have a scheduled deletion.", code="no_scheduled_deletion")

    before = {
        "deletion_scheduled_at": str(org.deletion_scheduled_at),
        "deletion_reason": org.deletion_reason,
        "deletion_grace_days": org.deletion_grace_days,
    }

    org.deletion_scheduled_at = None
    org.deletion_reason = ""
    org.deletion_grace_days = 0
    org.deletion_requested_by = None
    org.save(update_fields=["deletion_scheduled_at", "deletion_reason", "deletion_grace_days", "deletion_requested_by", "updated_at"])

    audit.record(
        "organization.deletion_cancelled",
        actor=actor,
        organization=org,
        target=org,
        target_repr=f"Organization {org.name} ({org.pk})",
        before=before,
        after={"deletion_scheduled_at": None, "deletion_reason": ""},
        request=request,
    )
    return org


def process_due_scheduled_deletions() -> int:
    """Executes permanent deletion for organizations whose scheduled deletion date has arrived."""
    due_orgs = Organization.objects.filter(
        deletion_scheduled_at__lte=timezone.now(),
    )
    count = 0
    for org in due_orgs:
        try:
            permanently_delete_organization(org, actor=org.deletion_requested_by, reason=org.deletion_reason)
            count += 1
        except Exception:
            pass
    return count


def permanently_delete_organization(org: Organization, *, actor, reason: str = "", request=None) -> tuple[bool, str]:
    """Permanently and immediately deletes an organization and all its tenant-scoped records from the database."""
    if actor is not None and not (actor.is_superuser or actor.is_staff or getattr(actor, "is_platform_admin", False)):
        raise PermissionDenied("Only platform administrators can delete organizations.")

    from django.db import connection, transaction

    org_name = org.name
    org_id = str(org.pk)
    user_ids = list(Membership.objects.filter(organization=org).values_list("user_id", flat=True))
    del_reason = (reason or org.deletion_reason or "").strip()

    audit.record(
        "organization.permanently_deleted",
        actor=actor,
        organization=org,
        target=org,
        target_repr=f"Organization {org_name} ({org_id})",
        before={"name": org.name, "status": org.status, "slug": org.slug, "reason": del_reason},
        request=request,
    )

    tenant_tables = [
        "sla_slabreach", "sla_slapauseevent", "sla_slaevent", "sla_slatracking",
        "sla_slatarget", "sla_escalationrule",
        "contracts_coveragecheck", "contracts_coverageexclusion", "contracts_coveredasset",
        "maintenance_maintenancecycle", "maintenance_maintenanceschedule", "maintenance_maintenanceplan",
        "workspace_travellog", "workspace_worknote", "workspace_technicianprofile", "workspace_shift",
        "workorders_workordersignoff", "workorders_closureapproval",
        "workorders_workorderevidence", "workorders_workordermaterial",
        "workorders_workorderlabor", "workorders_workorderassignment", "workorders_workorderevent",
        "portal_portalclosureconfirmation", "portal_portalassetgrant", "portal_portalaccount",
        "inventory_partreservation", "inventory_stockmovement", "inventory_workorderpart",
        "inventory_stockbalance", "inventory_part", "inventory_warehouse",
        "checklists_inspectionresponse", "checklists_finding", "checklists_inspection",
        "checklists_checklistitem", "checklists_checklisttemplate",
        "workorders_technicianprofile", "workorders_workorder",
        "incidents_servicerequestcomment", "incidents_servicerequesthistory",
        "incidents_downtime", "incidents_servicerequest",
        "sla_slaprofile", "contracts_coverageagreement", "contracts_serviceprovider",
        "notifications_notification", "dashboards_reportsnapshot",
        "identification_scanevent", "identification_assetidentifier",
        "assets_assetstatushistory", "assets_assetmeterreading", "assets_assetmeter",
        "assets_assetlocationhistory", "assets_assetdocument", "assets_assetcomponent",
        "assets_asset", "assets_assetcategory", "files_attachment",
        "sites_calendarholiday", "sites_operatingcalendar", "sites_sitecontact",
        "sites_zone", "sites_shift", "sites_site",
        "rbac_rolepermission", "rbac_membershiprole", "rbac_role",
        "core_webhookendpoint", "core_integrationevent", "core_documentsequence",
        "tenancy_membership",
    ]

    with transaction.atomic():
        with connection.cursor() as cur:
            existing_tables = set(connection.introspection.table_names(cur))
            # Clear nullable circular/self-referential FKs before leaf-to-parent deletion
            if "contracts_coverageagreement" in existing_tables:
                cur.execute(
                    "UPDATE contracts_coverageagreement SET sla_profile_id = NULL, renewed_from_id = NULL WHERE organization_id = %s",
                    [org_id],
                )
            if "sites_zone" in existing_tables:
                cur.execute("UPDATE sites_zone SET parent_id = NULL WHERE organization_id = %s", [org_id])
            if "incidents_servicerequest" in existing_tables:
                cur.execute("UPDATE incidents_servicerequest SET duplicate_of_id = NULL WHERE organization_id = %s", [org_id])

            allowed_tables = frozenset(tenant_tables)
            for tbl in tenant_tables:
                if tbl not in allowed_tables or tbl not in existing_tables:
                    continue
                if tbl == "rbac_rolepermission":
                    cur.execute(
                        "DELETE FROM rbac_rolepermission WHERE role_id IN (SELECT id FROM rbac_role WHERE organization_id = %s)",
                        [org_id],
                    )
                elif tbl == "rbac_membershiprole":
                    cur.execute(
                        "DELETE FROM rbac_membershiprole WHERE membership_id IN (SELECT id FROM tenancy_membership WHERE organization_id = %s)",
                        [org_id],
                    )
                else:
                    stmt = sql.SQL("DELETE FROM {} WHERE organization_id = %s").format(sql.Identifier(tbl))
                    cur.execute(stmt.as_string(cur.connection), [org_id])

            if connection.vendor == "postgresql" and "audit_auditlog" in existing_tables:
                cur.execute("SET CONSTRAINTS ALL DEFERRED")
                cur.execute("DELETE FROM tenancy_organization WHERE id = %s", [org_id])
                cur.execute("UPDATE audit_auditlog SET organization_id = NULL WHERE organization_id = %s", [org_id])
            else:
                if "audit_auditlog" in existing_tables:
                    cur.execute("UPDATE audit_auditlog SET organization_id = NULL WHERE organization_id = %s", [org_id])
                cur.execute("DELETE FROM tenancy_organization WHERE id = %s", [org_id])

    rbac_cache.invalidate_org_tenancy(org_id, user_ids=user_ids)
    return True, f"Organization '{org_name}' permanently deleted."


@transaction.atomic
def delete_organization(org: Organization, *, actor, reason: str = "", request=None) -> tuple[bool, str]:
    """Platform Admin organization deletion / decommissioning.

    Attempts hard-delete when safe (no protected foreign keys). If the organization
    holds historical records, transactions, or audit logs, safely decommissions it:
    locks the tenant, deactivates active memberships, and sets status to SUSPENDED,
    preserving full data integrity and compliance trails (D-012/D-029).
    """
    if actor is not None and not (actor.is_superuser or actor.is_staff or getattr(actor, "is_platform_admin", False)):
        raise PermissionDenied("Only platform administrators can delete organizations.")

    from django.db.models import ProtectedError

    org_name = org.name
    org_id = str(org.pk)
    user_ids = list(Membership.objects.filter(organization=org).values_list("user_id", flat=True))
    del_reason = (reason or org.deletion_reason or "").strip()

    audit.record(
        "organization.deleted",
        actor=actor,
        organization=org,
        target=org,
        target_repr=f"Organization {org_name} ({org_id})",
        before={"name": org.name, "status": org.status, "slug": org.slug, "reason": del_reason},
        request=request,
    )

    try:
        with transaction.atomic():
            org.delete()
        rbac_cache.invalidate_org_tenancy(org_id, user_ids=user_ids)
        return True, f"Organization '{org_name}' permanently deleted."
    except (ProtectedError, IntegrityError):
        Membership.objects.filter(organization=org, status=Membership.Status.ACTIVE).update(
            status=Membership.Status.SUSPENDED
        )
        rbac_cache.invalidate_org_tenancy(org.pk, user_ids=user_ids)
        actor_label = getattr(actor, "full_name", None) or getattr(actor, "email", "platform admin")
        org.status = Organization.Status.SUSPENDED
        now_str = timezone.now().strftime("%Y-%m-%d %H:%M:%S")
        if del_reason:
            org.suspended_reason = f"Deleted/Decommissioned by {actor_label} on {now_str}. Reason: {del_reason}"[:300]
        else:
            org.suspended_reason = f"Deleted/Decommissioned by {actor_label} on {now_str}"[:300]
        org.deletion_scheduled_at = None
        org.deletion_grace_days = 0
        org.save(update_fields=["status", "suspended_reason", "deletion_scheduled_at", "deletion_grace_days", "updated_at"])
        return False, f"Organization '{org_name}' contains protected historical records and was safely decommissioned (suspended and locked)."


# --- members ---------------------------------------------------------------------------------


def _invite(org, *, email, full_name, roles, invited_by, request=None, system=False,
            assignments=None, password=None) -> Membership:
    from apps.accounts import services as accounts

    email = _check_email(email)
    full_name = (full_name or "").strip()
    user = User.objects.filter(email__iexact=email).first()
    created_user = False
    if user is None:
        if not full_name:
            derived = email.split("@")[0].replace(".", " ").replace("_", " ").strip().title()
            full_name = derived or "Member"
        user = User.objects.create_user(email=email, password=password, full_name=full_name)
        created_user = True
    elif password and not user.has_usable_password():
        user.set_password(password)
        user.save()

    if Membership.objects.unscoped().filter(user=user, organization=org).exists():
        raise Conflict(f"This user ({user.email}) is already a member of this organization. You can view or edit their roles in the Users list.", code="already_member")

    is_direct = bool(password or user.has_usable_password())
    status = Membership.Status.ACTIVE if is_direct else Membership.Status.INVITED
    membership = Membership(
        organization=org, user=user, status=status, invited_by=invited_by,
        activated_at=timezone.now() if status == Membership.Status.ACTIVE else None,
    )
    membership.save()
    assignments = assignments if assignments is not None else [(r, None) for r in roles]
    rbac.set_membership_assignments(membership, assignments, actor=invited_by, request=request, system=system)
    audit.record("user.created" if is_direct else "user.invited", actor=invited_by, organization=org, target=membership,
                 target_repr=f"{user.email} @ {org.slug}",
                 after={"email": user.email, "status": status, "roles": sorted(rbac._describe(r, st) for r, st in assignments),
                        "new_account": created_user}, request=request)

    from apps.ui.utils import is_client_membership
    if is_client_membership(membership) or any(getattr(r, "system_key", None) == "client_requester" for r in roles):
        _sync_client_portal_account(org, membership, assignments, full_name=full_name)

    if not is_direct:
        accounts.queue_invitation_email(user, org, membership, new_account=created_user)

    return membership


def resolve_assignments(org, *, role_ids=None, site_ids=None, assignments=None) -> list:
    """Turns client input into validated [(Role, Site | None)] for ``org``.

    ``assignments`` = [{"role_id", "site_id" | None}]; otherwise every role in ``role_ids`` is granted for each
    site in ``site_ids`` (or organization-wide when no sites are given). Roles and sites must belong to ``org``."""
    from apps.sites.models import Site

    if assignments is not None:
        pairs = [(a["role_id"], a.get("site_id")) for a in assignments]
    else:
        sites = list(dict.fromkeys(site_ids or [])) or [None]
        pairs = [(rid, sid) for rid in dict.fromkeys(role_ids or []) for sid in sites]
    role_keys = {rid for rid, _ in pairs}
    site_keys = {sid for _, sid in pairs if sid is not None}
    roles = {r.pk: r for r in Role.objects.unscoped().filter(organization=org, pk__in=role_keys)}
    if len(roles) != len(role_keys):
        raise ValidationFailed("One or more roles are invalid for this organization.", code="invalid_roles")
    sites = {x.pk: x for x in Site.objects.unscoped().filter(organization=org, pk__in=site_keys)}
    if len(sites) != len(site_keys):
        raise ValidationFailed("One or more sites are invalid for this organization.", code="invalid_sites")
    out = []
    for rid, sid in pairs:
        if sid is not None and roles[rid].is_owner:
            raise ValidationFailed("The Owner role cannot be limited to a site.", code="owner_not_site_scoped")
        out.append((roles[rid], sites[sid] if sid is not None else None))
    return out


@transaction.atomic
def invite_member(org, *, email, full_name, role_ids=None, actor, request=None, site_ids=None,
                  assignments=None, password=None) -> Membership:
    resolved = resolve_assignments(org, role_ids=role_ids, site_ids=site_ids, assignments=assignments)
    if not resolved:
        raise ValidationFailed("Assign at least one role.", code="roles_required")
    return _invite(org, email=email, full_name=full_name, roles=[r for r, _ in resolved], invited_by=actor,
                   request=request, assignments=resolved, password=password)


@transaction.atomic
def resend_invitation(membership: Membership, *, actor, request=None):
    from apps.accounts import services as accounts

    if membership.status != Membership.Status.INVITED:
        raise Conflict("Only pending invitations can be re-sent.", code="not_pending")
    audit.record("user.invitation_resent", actor=actor, organization=membership.organization,
                 target=membership, target_repr=membership.user.email, request=request)
    accounts.queue_invitation_email(membership.user, membership.organization, membership, new_account=True)


@transaction.atomic
def update_member(membership: Membership, *, actor, full_name=None, job_title=None, role_ids=None, request=None,
                  site_ids=None, assignments=None):
    user = membership.user
    before = {"full_name": user.full_name, "job_title": membership.job_title}
    if full_name is not None:
        if not full_name.strip():
            raise ValidationFailed("Full name is required.")
        user.full_name = full_name.strip()
        user.save(update_fields=["full_name"])
    if job_title is not None:
        membership.job_title = job_title.strip()
        membership.save(update_fields=["job_title", "updated_at"])
    if role_ids is not None or assignments is not None:
        resolved = resolve_assignments(membership.organization, role_ids=role_ids, site_ids=site_ids,
                                       assignments=assignments)
        if not resolved:
            raise ValidationFailed("Assign at least one valid role.", code="invalid_roles")
        rbac.set_membership_assignments(membership, resolved, actor=actor, request=request)
        from apps.ui.utils import is_client_membership
        if is_client_membership(membership):
            _sync_client_portal_account(membership.organization, membership, resolved)
    after = {"full_name": user.full_name, "job_title": membership.job_title}
    if before != after:
        audit.record("user.updated", actor=actor, organization=membership.organization, target=membership,
                     target_repr=user.email, before=before, after=after, request=request)


@transaction.atomic
def add_role_assignment(membership: Membership, *, role_id, site_id=None, actor, request=None):
    """Adds one role (organization-wide, or for one site) without touching the other assignments."""
    current = [(mr.role, mr.site) for mr in membership.membership_roles.select_related("role", "site")]
    new = resolve_assignments(membership.organization, assignments=[{"role_id": role_id, "site_id": site_id}])
    rbac.set_membership_assignments(membership, current + new, actor=actor, request=request)


@transaction.atomic
def remove_role_assignment(membership: Membership, *, assignment_id, actor, request=None):
    mrs = list(membership.membership_roles.select_related("role", "site"))
    keep = [(mr.role, mr.site) for mr in mrs if str(mr.pk) != str(assignment_id)]
    if len(keep) == len(mrs):
        raise NotFound("Role assignment not found.")
    if not keep:
        raise ValidationFailed("A member must keep at least one role; deactivate the member instead.",
                               code="roles_required")
    rbac.set_membership_assignments(membership, keep, actor=actor, request=request)


@transaction.atomic
def set_member_active(membership: Membership, *, active: bool, actor, request=None):
    if membership.user_id == getattr(actor, "pk", None):
        raise Conflict("You cannot change your own access.", code="self_change")
    target = Membership.Status.ACTIVE if active else Membership.Status.SUSPENDED
    if membership.status == target:
        raise Conflict(f"Member is already {target.lower()}.", code="no_change")
    if membership.status == Membership.Status.INVITED and active:
        raise Conflict("Pending invitations are activated by the user.", code="not_activated")
    if not active:
        rbac.assert_not_last_owner(membership)
    before = {"status": membership.status}
    membership.status = target
    if active and membership.activated_at is None:
        membership.activated_at = timezone.now()
    rbac.clear_cache(membership)
    membership.save(update_fields=["status", "activated_at", "updated_at"])
    rbac_cache.invalidate_membership(membership)
    user = membership.user
    if not active:
        other_active = Membership.objects.filter(user=user, status=Membership.Status.ACTIVE).exclude(pk=membership.pk).exists()
        if not other_active and not (user.is_superuser or user.is_staff or getattr(user, "is_platform_admin", False)):
            user.is_active = False
            user.save(update_fields=["is_active"])
    else:
        if not user.is_active:
            user.is_active = True
            user.save(update_fields=["is_active"])
    audit.record("user.reactivated" if active else "user.deactivated", actor=actor,
                 organization=membership.organization, target=membership, target_repr=membership.user.email,
                 before=before, after={"status": membership.status}, request=request)


def get_membership(org, pk) -> Membership:
    try:
        pk = uuid.UUID(str(pk))
    except ValueError as exc:
        raise NotFound("Member not found.") from exc
    m = Membership.objects.unscoped().filter(organization=org, pk=pk).select_related("user").first()
    if m is None:
        raise NotFound("Member not found.")
    return m
