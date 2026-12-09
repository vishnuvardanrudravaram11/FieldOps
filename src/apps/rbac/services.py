"""RBAC service layer: permission sync, system-role seeding, authorization checks, role management.

Authorization decision (docs/blueprint/06):
    identity + org membership + permission + tenant object + scope + valid state
``has_permission`` answers the *permission* term for an already-verified, active membership; the tenant
object term is enforced by ``TenantManager``; the state term by ``core.workflow``.
"""
from __future__ import annotations

import dataclasses
import uuid
from fnmatch import fnmatchcase

from django.db import transaction
from django.db.models import ProtectedError, Q
from django.utils import timezone

from apps.audit import services as audit
from apps.core.exceptions import Conflict, PermissionDenied, ValidationFailed

from . import cache as rbac_cache
from . import catalog
from .models import MembershipRole, Permission, Role, RolePermission
from .role_templates import BY_KEY, TEMPLATES

# --- catalog / system roles ------------------------------------------------------------------


def _sync_and_map_permissions() -> tuple[int, dict[str, Permission]]:
    """Sync in-code catalog to ``Permission`` in batch and return ``(created_count, {code: Permission})``."""
    existing_by_code = {p.code: p for p in Permission.objects.all()}
    to_create: list[Permission] = []
    to_update: list[Permission] = []
    now = timezone.now()
    for d in catalog.all_defs():
        perm = existing_by_code.get(d.code)
        if perm is None:
            perm = Permission(code=d.code, module=d.module, description=d.description)
            to_create.append(perm)
            existing_by_code[d.code] = perm
        elif (perm.module, perm.description) != (d.module, d.description):
            perm.module = d.module
            perm.description = d.description
            perm.updated_at = now
            to_update.append(perm)
    if to_create:
        Permission.objects.bulk_create(to_create, ignore_conflicts=True)
    if to_update:
        Permission.objects.bulk_update(to_update, ["module", "description", "updated_at"])
    return len(to_create), existing_by_code


def sync_permissions() -> int:
    """Mirrors the in-code catalog into the Permission table. Returns number of rows created."""
    created, _ = _sync_and_map_permissions()
    return created


def _template_codes(template) -> set[str]:
    codes = catalog.all_codes()
    matched = {c for c in codes if any(fnmatchcase(c, p) for p in template.patterns)}
    literal = {p for p in template.patterns if not any(ch in p for ch in "*?[")}
    return {c for c in matched
            if c in literal or not any(fnmatchcase(c, x) for x in getattr(template, "excludes", ()))}


@transaction.atomic
def seed_system_roles(org, prune_extra: bool = False) -> dict[str, Role]:
    """Creates any missing system roles for ``org`` and adds missing template permissions in batch.
    When ``prune_extra=True``, also removes unapproved extra permissions from system roles."""
    from apps.core.tenant import get_current_org

    ctx = get_current_org()
    if ctx is not None and org.pk != ctx.pk:
        raise ValueError("Cross-tenant write blocked: object organization differs from active tenant.")

    _, perm_by_code = _sync_and_map_permissions()
    org_roles = list(Role.objects.unscoped().filter(organization=org))
    role_by_syskey = {r.system_key: r for r in org_roles if r.system_key}
    rp_codes_by_role: dict[uuid.UUID, set[str]] = {}
    for role_id, code in RolePermission.objects.filter(role__organization=org).values_list("role_id", "permission__code"):
        rp_codes_by_role.setdefault(role_id, set()).add(code)

    roles: dict[str, Role] = {}
    roles_to_create: list[Role] = []
    roles_to_update: list[Role] = []
    now = timezone.now()

    for tpl in TEMPLATES:
        role = role_by_syskey.get(tpl.key)
        target_name_ci = tpl.name.casefold()
        conflicting = [
            r for r in org_roles
            if r.name.casefold() == target_name_ci and (role is None or r.pk != role.pk)
        ]
        for existing_with_name in conflicting:
            if role is None:
                role = existing_with_name
                role.system_key = tpl.key
                role.is_owner = tpl.is_owner
                role.name = tpl.name
                role.description = tpl.description
                role.save(update_fields=["system_key", "is_owner", "name", "description"])
                role_by_syskey[tpl.key] = role
            else:
                existing_mrs = {
                    (mr.membership_id, mr.site_id)
                    for mr in MembershipRole.objects.filter(role=role)
                }
                for mr in list(MembershipRole.objects.filter(role=existing_with_name)):
                    if (mr.membership_id, mr.site_id) not in existing_mrs:
                        mr.role = role
                        mr.save(update_fields=["role"])
                        existing_mrs.add((mr.membership_id, mr.site_id))
                    else:
                        mr.delete()

                try:
                    from apps.sla.models import EscalationTier
                    EscalationTier.objects.filter(notify_role=existing_with_name).update(notify_role=role)
                except Exception:
                    pass

                target_have = rp_codes_by_role.setdefault(role.pk, set())
                for rp in list(RolePermission.objects.filter(role=existing_with_name).select_related("permission")):
                    if rp.permission.code not in target_have:
                        rp.role = role
                        rp.save(update_fields=["role"])
                        target_have.add(rp.permission.code)
                    else:
                        rp.delete()
                rp_codes_by_role.pop(existing_with_name.pk, None)

                try:
                    existing_with_name.delete()
                except Exception:
                    existing_with_name.name = f"{tpl.name} (Archived)"
                    existing_with_name.save(update_fields=["name"])
                org_roles = [r for r in org_roles if r.pk != existing_with_name.pk]

        if role is None:
            role = Role(
                organization=org,
                name=tpl.name,
                description=tpl.description,
                system_key=tpl.key,
                is_owner=tpl.is_owner,
            )
            roles_to_create.append(role)
            org_roles.append(role)
            role_by_syskey[tpl.key] = role
            rp_codes_by_role[role.pk] = set()
        elif role.name != tpl.name or role.description != tpl.description:
            role.name = tpl.name
            role.description = tpl.description
            role.updated_at = now
            roles_to_update.append(role)

        roles[tpl.key] = role

    if roles_to_create:
        Role.objects.bulk_create(roles_to_create)
    if roles_to_update:
        Role.objects.bulk_update(roles_to_update, ["name", "description", "updated_at"])

    rp_to_create: list[RolePermission] = []
    for role in roles.values():
        tpl = BY_KEY.get(role.system_key)
        if not tpl:
            continue
        expected = _template_codes(tpl)
        have = rp_codes_by_role.get(role.pk, set())
        for code in sorted(expected - have):
            rp_to_create.append(RolePermission(role=role, permission=perm_by_code[code]))
        if prune_extra and not tpl.is_owner:
            extra = have - expected
            if extra:
                RolePermission.objects.filter(role=role, permission__code__in=extra).delete()

    if rp_to_create:
        RolePermission.objects.bulk_create(rp_to_create, ignore_conflicts=True)

    rbac_cache.invalidate_org_rbac(org.pk)
    return roles


def sync_all_organizations(prune_extra: bool = False) -> int:
    from apps.tenancy.models import Organization

    count = 0
    for org in Organization.objects.all():
        seed_system_roles(org, prune_extra=prune_extra)
        count += 1
    return count


# --- checks ----------------------------------------------------------------------------------


def clear_cache(membership):
    rbac_cache.invalidate_membership(membership)


def membership_permissions(membership) -> frozenset[str]:
    """Organization-WIDE permission codes of an ACTIVE or INVITED membership (cached per request and Redis).
    Roles assigned for a single site contribute nothing here; see ``site_permissions``."""
    cached = getattr(membership, "_perm_cache", None)
    if cached is not None:
        return cached
    if membership is None or not (membership.is_active or getattr(membership, "status", None) == "INVITED"):
        return frozenset()
    if isinstance(getattr(membership, "pk", None), uuid.UUID | int) and isinstance(
        getattr(membership, "organization_id", None), uuid.UUID | int
    ):
        return rbac_cache.get_membership_rbac_bundle(membership)["org_codes"]
    roles = Role.objects.unscoped().filter(
        organization_id=membership.organization_id, membership_roles__membership=membership,
        membership_roles__site__isnull=True,
    )
    if roles.filter(is_owner=True).exists():
        perms = frozenset(catalog.all_codes())
    else:
        org_perms = set(
            RolePermission.objects.filter(role__in=roles).values_list("permission__code", flat=True)
        )
        perms = catalog.expand(org_perms)
    membership._perm_cache = perms
    return perms


def site_permissions(membership) -> dict:
    """{site_id: permission codes} from roles assigned for specific sites. Only permissions registered as
    ``site_scoped`` are honoured, so a site assignment can never widen organization-level rights."""
    cached = getattr(membership, "_site_perm_cache", None)
    if cached is not None:
        return cached
    if membership is None or not (membership.is_active or getattr(membership, "status", None) == "INVITED"):
        return {}
    if isinstance(getattr(membership, "pk", None), uuid.UUID | int) and isinstance(
        getattr(membership, "organization_id", None), uuid.UUID | int
    ):
        return rbac_cache.get_membership_rbac_bundle(membership)["site_perms"]
    scopable = catalog.site_scoped_codes()
    rows = MembershipRole.objects.filter(
        membership=membership, site__isnull=False, role__is_owner=False,
        site__organization_id=membership.organization_id,
    ).values_list("site_id", "role__role_permissions__permission__code")
    acc: dict = {}
    for site_id, code in rows:
        if code and code in scopable:
            acc.setdefault(site_id, set()).add(code)
    result = {k: catalog.expand(v) for k, v in acc.items()}
    membership._site_perm_cache = result
    return result


def _site_id(site):
    return getattr(site, "pk", site)


def has_permission(membership, code: str | tuple | list | set, site=None) -> bool:
    """Is ``code`` granted organization-wide, or (when ``site`` is given) for that site by a site-scoped role?
    Without ``site`` only organization-wide grants count (strict)."""
    if membership is None:
        return False
    if isinstance(code, (tuple, list, set)):
        return any(has_permission(membership, c, site=site) for c in code)
    if code == "__member__":
        return getattr(membership, "is_active", False)
    if not catalog.is_registered(code):
        raise ValueError(f"Unknown permission code '{code}' (not in catalog).")
    if code in membership_permissions(membership):
        return True
    if site is not None:
        return code in site_permissions(membership).get(_site_id(site), frozenset())
    return False


_SITE_CUSTOM_READ_CODES = frozenset({"user.view", "role.view", "checklist.view", "organization.view"})


def has_permission_anywhere(membership, code: str | tuple | list | set) -> bool:
    """Granted organization-wide OR for at least one site: the gate for list/detail endpoints, which must then
    restrict data with ``site_scope``."""
    if isinstance(code, (tuple, list, set)):
        return any(has_permission_anywhere(membership, c) for c in code)
    if code == "__member__":
        return getattr(membership, "is_active", False)
    if has_permission(membership, code):
        return True
    if any(code in perms for perms in site_permissions(membership).values()):
        return True
    if (
        code in _SITE_CUSTOM_READ_CODES
        and membership is not None
        and (membership.is_active or getattr(membership, "status", None) == "INVITED")
        and isinstance(getattr(membership, "pk", None), uuid.UUID | int)
        and isinstance(getattr(membership, "organization_id", None), uuid.UUID | int)
    ):
        return code in rbac_cache.get_membership_rbac_bundle(membership)["all_site_codes"]
    return False


@dataclasses.dataclass(frozen=True)
class SiteScope:
    """The sites a membership may reach for one permission: every site, or an explicit id set."""

    all_sites: bool
    site_ids: frozenset = frozenset()

    def allows(self, site) -> bool:
        return self.all_sites or _site_id(site) in self.site_ids

    def filter(self, qs, field: str = "site_id"):
        """Restricts a queryset to the permitted sites (server-side; never rely on templates)."""
        return qs if self.all_sites else qs.filter(**{f"{field}__in": self.site_ids})


def site_scope(membership, code: str) -> SiteScope:
    if membership is None:
        return SiteScope(False)
    if has_permission(membership, code):
        return SiteScope(True)
    return SiteScope(False, frozenset(
        sid for sid, perms in site_permissions(membership).items() if code in perms))


def user_ids_with_permission(org, code: str, site=None) -> set:
    """Return ACTIVE user PKs in ``org`` holding ``code`` org-wide (or scoped to ``site``)."""
    if not catalog.is_registered(code):
        raise ValueError(f"Unknown permission code '{code}' (not in catalog).")
    from apps.tenancy.models import Membership

    org_id = getattr(org, "pk", org)
    implying = catalog.implying_codes(code)
    perm_q = Q(membership_roles__site__isnull=True) & (
        Q(membership_roles__role__is_owner=True)
        | Q(membership_roles__role__role_permissions__permission__code__in=implying)
    )
    if site is not None:
        site_pk = _site_id(site)
        scopable_implying = implying & catalog.site_scoped_codes()
        if scopable_implying:
            perm_q |= Q(
                membership_roles__site_id=site_pk,
                membership_roles__role__is_owner=False,
                membership_roles__role__role_permissions__permission__code__in=scopable_implying,
            )
    return set(
        Membership.objects.unscoped()
        .filter(
            organization_id=org_id,
            status=Membership.Status.ACTIVE,
            membership_roles__role__organization_id=org_id,
        )
        .filter(perm_q)
        .values_list("user_id", flat=True)
        .distinct()
    )


def has_role_assignment_permission(membership, site=None) -> bool:
    """Checks whether the membership has role-assignment authority (user.update),
    either org-wide, or for a specific site."""
    if membership is None or not membership.is_active:
        return False
    if is_owner(membership):
        return True
    if has_permission(membership, "user.update"):
        return True
    if isinstance(getattr(membership, "pk", None), uuid.UUID | int) and isinstance(
        getattr(membership, "organization_id", None), uuid.UUID | int
    ):
        bundle = rbac_cache.get_membership_rbac_bundle(membership)
        if "user.update" in bundle["raw_org_codes"] or "user.update" in bundle["org_codes"]:
            return True
        if site is not None:
            return "user.update" in bundle["site_raw_codes"].get(_site_id(site), frozenset())
        return "user.update" in bundle["all_site_codes"]
    qs = MembershipRole.objects.filter(
        membership=membership,
        role__role_permissions__permission__code="user.update",
    )
    if site is not None:
        qs = qs.filter(site_id=_site_id(site))
    return qs.exists()


def authorized_sites_for_actor(actor_membership) -> SiteScope:
    """The SiteScope of sites the actor is authorized to manage or assign roles for."""
    if actor_membership is None or not actor_membership.is_active:
        return SiteScope(False)
    if is_owner(actor_membership):
        return SiteScope(True)

    # Actor MUST hold role-assignment authority (user.update).
    # site.update alone DOES NOT grant permission to assign user roles.
    if not has_role_assignment_permission(actor_membership):
        return SiteScope(False)

    has_org_user_update = has_permission(actor_membership, "user.update")
    if not has_org_user_update:
        # Only has site-scoped user.update
        if isinstance(getattr(actor_membership, "pk", None), uuid.UUID | int) and isinstance(
            getattr(actor_membership, "organization_id", None), uuid.UUID | int
        ):
            bundle = rbac_cache.get_membership_rbac_bundle(actor_membership)
            site_ids = {sid for sid, codes in bundle["site_raw_codes"].items() if "user.update" in codes}
        else:
            site_ids = set(
                MembershipRole.objects.filter(
                    membership=actor_membership,
                    site__isnull=False,
                    site__organization_id=actor_membership.organization_id,
                    role__role_permissions__permission__code="user.update",
                ).values_list("site_id", flat=True)
            )
        return SiteScope(False, frozenset(site_ids))

    # Actor has org-wide user.update.
    # Check if their site management authority is explicitly scoped:
    site_update_scope = site_scope(actor_membership, "site.update")
    site_view_scope = site_scope(actor_membership, "site.view")
    if site_update_scope.all_sites or site_view_scope.all_sites:
        return SiteScope(True)

    scoped_sites = set(site_update_scope.site_ids) | set(site_view_scope.site_ids)
    if not scoped_sites:
        return SiteScope(True)
    return SiteScope(False, frozenset(scoped_sites))


def is_owner(membership) -> bool:
    if membership is None:
        return False
    if getattr(membership, "is_active", True) is False or not getattr(membership, "pk", None):
        return False
    if isinstance(membership.pk, uuid.UUID | int) and isinstance(
        getattr(membership, "organization_id", None), uuid.UUID | int
    ):
        return rbac_cache.get_membership_rbac_bundle(membership)["is_owner"]
    return bool(MembershipRole.objects.filter(membership=membership, role__is_owner=True, site__isnull=True).exists())


def is_stores_manager(membership) -> bool:
    """Checks whether the membership is assigned the Stores / Inventory role."""
    if membership is None:
        return False
    is_active = getattr(membership, "is_active", True)
    if is_active is False:
        return False
    if is_owner(membership):
        return False
    if isinstance(getattr(membership, "pk", None), uuid.UUID | int) and isinstance(
        getattr(membership, "organization_id", None), uuid.UUID | int
    ):
        bundle = rbac_cache.get_membership_rbac_bundle(membership)
        return "stores_manager" in bundle["role_keys"] or bool(
            bundle["role_names"] & {"Stores Manager", "Stores / Inventory", "Stores", "Stores / Inventory Manager"}
        )
    return (
        MembershipRole.objects.filter(membership=membership, role__system_key="stores_manager").exists()
        or MembershipRole.objects.filter(
            membership=membership,
            role__name__in={"Stores Manager", "Stores / Inventory", "Stores", "Stores / Inventory Manager"},
        ).exists()
    )


def is_supervisor(membership) -> bool:
    """Checks whether the membership is assigned the Supervisor role."""
    if membership is None:
        return False
    is_active = getattr(membership, "is_active", True)
    if is_active is False:
        return False
    if is_owner(membership):
        return False
    if isinstance(getattr(membership, "pk", None), uuid.UUID | int) and isinstance(
        getattr(membership, "organization_id", None), uuid.UUID | int
    ):
        bundle = rbac_cache.get_membership_rbac_bundle(membership)
        return "supervisor" in bundle["role_keys"] or bool(
            bundle["role_names"] & {"Supervisor", "Field Supervisor", "Operations Supervisor"}
        )
    return (
        MembershipRole.objects.filter(membership=membership, role__system_key="supervisor").exists()
        or MembershipRole.objects.filter(
            membership=membership,
            role__name__in={"Supervisor", "Field Supervisor", "Operations Supervisor"},
        ).exists()
    )


# --- owner protection ----------------------------------------------------------------------


def owner_memberships(org, *, exclude=None):
    from apps.tenancy.models import Membership

    qs = Membership.objects.unscoped().filter(
        organization=org,
        status=Membership.Status.ACTIVE,
        membership_roles__role__is_owner=True,
    )
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    return qs.distinct()


def assert_not_last_owner(membership):
    if is_owner(membership) or MembershipRole.objects.filter(membership=membership, role__is_owner=True).exists():
        if not owner_memberships(membership.organization, exclude=membership).exists():
            raise Conflict(
                "An organization must keep at least one Owner.", code="last_owner",
            )


# --- membership role assignment ----------------------------------------------------------------


def _describe(role, site) -> str:
    return f"{role.name} @ {site.code}" if site is not None else role.name


@transaction.atomic
def set_membership_roles(membership, roles: list[Role], *, actor, request=None, system: bool = False):
    """Replaces ALL role assignments of a membership with organization-wide ``roles``."""
    set_membership_assignments(membership, [(r, None) for r in roles], actor=actor, request=request,
                               system=system)


@transaction.atomic
def set_membership_assignments(membership, assignments: list, *, actor, request=None, system: bool = False):
    """Replaces the role assignments of a membership. ``assignments`` = [(Role, Site | None)]; a ``None`` site
    means organization-wide. Only Owners may grant or revoke the Owner role, which is always org-wide."""
    org = membership.organization
    wanted: dict = {}
    for role, site in assignments:
        if role.organization_id != org.pk:
            raise ValidationFailed("Role belongs to a different organization.", code="cross_tenant_role")
        if site is not None and site.organization_id != org.pk:
            raise ValidationFailed("Site belongs to a different organization.", code="cross_tenant_site")
        if site is not None and role.is_owner:
            raise ValidationFailed("The Owner role is organization-wide and cannot be limited to a site.",
                                   code="owner_not_site_scoped")
        wanted[(role.pk, _site_id(site))] = (role, site)
    current = {(mr.role_id, mr.site_id): mr
               for mr in MembershipRole.objects.filter(membership=membership).select_related("role", "site")}
    touches_owner = any(r.is_owner for key, (r, _) in wanted.items() if key not in current) or any(
        mr.role.is_owner for key, mr in current.items() if key not in wanted
    )
    if touches_owner and not system:
        actor_membership = _membership_of(actor, org)
        if not is_owner(actor_membership):
            raise PermissionDenied("Only an Owner can grant or revoke the Owner role.", code="owner_only")
    if not system and actor is not None:
        actor_membership = _membership_of(actor, org)
        if actor_membership is not None and not is_owner(actor_membership):
            new_assignments = {k: v for k, v in wanted.items() if k not in current}
            if new_assignments:
                if membership.user_id == getattr(actor, "pk", None):
                    raise PermissionDenied("You cannot assign new roles to yourself.", code="self_assignment")
                if not has_role_assignment_permission(actor_membership):
                    raise PermissionDenied(
                        "You do not have permission to assign roles.",
                        code="permission_denied",
                    )
                actor_site_scope = authorized_sites_for_actor(actor_membership)
                actor_org_perms = set(membership_permissions(actor_membership))
                actor_site_perms = site_permissions(actor_membership)
                new_role_ids = {r.pk for r, _ in new_assignments.values()}
                perms_by_role: dict[uuid.UUID, set[str]] = {}
                if new_role_ids:
                    for rid, code in RolePermission.objects.filter(role_id__in=new_role_ids).values_list("role_id", "permission__code"):
                        perms_by_role.setdefault(rid, set()).add(code)
                scopable = catalog.site_scoped_codes()
                for (_role_pk, _sid), (r, site) in new_assignments.items():
                    r_perms = perms_by_role.get(r.pk, set())
                    if site is None:
                        if not actor_site_scope.all_sites:
                            raise PermissionDenied(
                                "Organization-wide role assignment requires full site authority.",
                                code="site_scope_exceeded",
                            )
                        excess = r_perms - actor_org_perms
                        if excess:
                            raise PermissionDenied(
                                "Cannot assign roles with permissions beyond your own authority.",
                                code="privilege_escalation",
                                details={"excess": sorted(excess)},
                            )
                    else:
                        if not actor_site_scope.allows(site):
                            raise PermissionDenied(
                                f"You do not have permission to assign roles for site {getattr(site, 'code', site)}.",
                                code="unauthorized_site",
                            )
                        site_key = _site_id(site)
                        site_perms_for_site = set(actor_site_perms.get(site_key, frozenset()))
                        actor_effective = actor_org_perms | site_perms_for_site
                        r_site_perms = {c for c in r_perms if c in scopable}
                        excess = r_site_perms - actor_effective
                        if excess:
                            raise PermissionDenied(
                                "Cannot assign roles with permissions beyond your own authority.",
                                code="privilege_escalation",
                                details={"excess": sorted(excess)},
                            )
    removed_owner = any(mr.role.is_owner for key, mr in current.items() if key not in wanted)
    if removed_owner and not any(r.is_owner for r, _ in wanted.values()):
        assert_not_last_owner(membership)

    before = sorted(_describe(mr.role, mr.site) for mr in current.values())
    to_delete_ids = [mr.pk for key, mr in current.items() if key not in wanted]
    if to_delete_ids:
        MembershipRole.objects.filter(pk__in=to_delete_ids).delete()
    to_create = [
        MembershipRole(membership=membership, role=r, site=site)
        for key, (r, site) in wanted.items()
        if key not in current
    ]
    if to_create:
        MembershipRole.objects.bulk_create(to_create, ignore_conflicts=True)
    clear_cache(membership)
    after = sorted(_describe(r, s) for r, s in wanted.values())
    if before != after:
        audit.record("membership.roles_changed", actor=actor, organization=org, target=membership,
                     before={"roles": before}, after={"roles": after}, request=request)


def _membership_of(user, org):
    from apps.tenancy.models import Membership

    if user is None:
        return None
    return Membership.objects.unscoped().filter(user=user, organization=org).first()


# --- role management -------------------------------------------------------------------------


@transaction.atomic
def create_role(org, *, name: str, description: str, permission_codes: list[str], actor, request=None) -> Role:
    name = name.strip()
    if not name:
        raise ValidationFailed("Role name is required.")
    if Role.objects.unscoped().filter(organization=org, name__iexact=name).exists():
        raise Conflict("A role with this name already exists.", code="duplicate_role")
    actor_membership = _membership_of(actor, org)
    if actor_membership is not None and not is_owner(actor_membership):
        actor_org_perms = set(membership_permissions(actor_membership))
        excess = set(permission_codes) - actor_org_perms
        if excess:
            raise PermissionDenied(
                "Cannot create a role with permissions beyond your own authority.",
                code="privilege_escalation",
                details={"excess": sorted(excess)},
            )
    role = Role(organization=org, name=name, description=description.strip())
    role.save()
    _apply_permissions(role, permission_codes)
    audit.record("role.created", actor=actor, organization=org, target=role,
                 after={"name": name, "permissions": sorted(permission_codes)}, request=request)
    rbac_cache.invalidate_org_rbac(org.pk)
    return role


@transaction.atomic
def update_role(role: Role, *, name: str, description: str, permission_codes: list[str], actor, request=None):
    if role.is_owner:
        raise PermissionDenied("The Owner role is locked.", code="role_locked")
    name = name.strip()
    if not name:
        raise ValidationFailed("Role name is required.")
    clean_permissions = [p for p in permission_codes if p]
    if role.is_system and not clean_permissions:
        raise ValidationFailed("System roles cannot be stripped of permissions.", code="system_role")
    if role.is_system and name != role.name:
        aliases_map = {
            "admin": {"Super Admin", "Owner/Super Admin", "Owner / Super Admin", "Owner/Superadmin"},
            "technician": {"Technician", "Field Technician", "Lead Field Technician"},
            "stores_manager": {"Stores Manager", "Stores / Inventory", "Stores", "Stores / Inventory Manager"},
            "auditor": {"Auditor", "Auditor / Report Consumer", "Auditor / Compliance", "Compliance", "Compliance & Audit Officer"},
            "owner": {"Organization Owner", "Super Admin", "Super Admin / Organization Owner", "Owner/Super Admin", "Owner / Super Admin", "Owner/Superadmin"},
            "supervisor": {"Supervisor", "Maintenance Supervisor"},
            "service_manager": {"Service Manager", "Service & SLA Manager"},
            "service_dispatcher": {"Service Dispatcher"},
            "asset_manager": {"Asset Manager"},
            "maintenance_planner": {"Maintenance Planner"},
            "client_requester": {"Client / Requester"},
        }
        valid_names = {role.name} | aliases_map.get(role.system_key, set())
        tmpl = BY_KEY.get(role.system_key)
        if tmpl:
            valid_names.add(tmpl.name)
        if name not in valid_names:
            raise ValidationFailed("System roles cannot be renamed.", code="system_role")
    if Role.objects.unscoped().filter(organization=role.organization, name__iexact=name).exclude(pk=role.pk).exists():
        raise Conflict("A role with this name already exists.", code="duplicate_role")
    actor_membership = _membership_of(actor, role.organization)
    if actor_membership is not None and not is_owner(actor_membership):
        actor_org_perms = set(membership_permissions(actor_membership))
        excess = set(permission_codes) - actor_org_perms
        if excess:
            raise PermissionDenied(
                "Cannot grant permissions beyond your own authority.",
                code="privilege_escalation",
                details={"excess": sorted(excess)},
            )
    before = {"name": role.name, "description": role.description,
              "permissions": sorted(role.role_permissions.values_list("permission__code", flat=True))}
    role.name, role.description = name, description.strip()
    role.save()
    _apply_permissions(role, permission_codes)
    audit.record("role.updated", actor=actor, organization=role.organization, target=role, before=before,
                 after={"name": name, "description": role.description, "permissions": sorted(permission_codes)},
                 request=request)
    rbac_cache.invalidate_org_rbac(role.organization_id)


def _apply_permissions(role: Role, codes: list[str]):
    codes = set(codes)
    unknown = codes - catalog.all_codes()
    if unknown:
        raise ValidationFailed("Unknown permissions.", details={"unknown": sorted(unknown)})
    existing_codes = set(
        RolePermission.objects.filter(role=role).values_list("permission__code", flat=True)
    )
    to_remove = existing_codes - codes
    if to_remove:
        RolePermission.objects.filter(role=role, permission__code__in=to_remove).delete()
    to_add = codes - existing_codes
    if to_add:
        perm_by_code = {p.code: p for p in Permission.objects.filter(code__in=to_add)}
        RolePermission.objects.bulk_create(
            [RolePermission(role=role, permission=perm_by_code[c]) for c in to_add],
            ignore_conflicts=True,
        )
    rbac_cache.invalidate_org_rbac(role.organization_id)


@transaction.atomic
def delete_role(role: Role, *, actor, request=None):
    if role.is_system:
        raise PermissionDenied("System roles cannot be deleted.", code="system_role")
    if role.membership_roles.exists():
        raise Conflict("Role is assigned to users; reassign them first.", code="role_in_use")
    snap = {"name": role.name}
    org = role.organization
    pk = role.pk
    try:
        role.delete()
    except ProtectedError as exc:
        raise Conflict("Role is in use and cannot be deleted.", code="role_in_use") from exc
    rbac_cache.invalidate_org_rbac(org.pk)
    audit.record("role.deleted", actor=actor, organization=org, target_repr=f"Role {snap['name']} ({pk})",
                 before=snap, request=request)


def system_role_by_key(org, key: str) -> Role:
    if key not in BY_KEY:
        raise KeyError(key)
    return Role.objects.unscoped().get(organization=org, system_key=key)


def role_organization_id(role_id):
    return Role.objects.unscoped().filter(pk=role_id).values_list("organization_id", flat=True).first()
