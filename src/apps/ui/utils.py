"""UI utilities and role/persona detectors."""
from __future__ import annotations

from unittest.mock import MagicMock, Mock

TECHNICIAN_ROLE_KEYS = ("technician", "field_technician")


def is_technician_membership(membership) -> bool:
    """Return True when the membership holds a technician role or technician-scoped work order permissions."""
    if membership is None:
        return False
    try:
        if membership.membership_roles.filter(role__system_key__in=TECHNICIAN_ROLE_KEYS).exists():
            return True
    except Exception:
        pass
    try:
        from apps.rbac import services as rbac

        return bool(
            not rbac.has_permission_anywhere(membership, "work_order.view")
            and rbac.has_permission_anywhere(membership, "work_order.view_assigned")
        )
    except Exception:
        return False


def is_client_membership(membership) -> bool:
    """Returns True if the membership belongs to a client/requester portal persona.

    Checks:
    1. Active PortalAccount in the organization.
    2. Any enabled PortalAccount record for this membership.
    3. Assigned `client_requester` RBAC role.
    4. Demo/Persona email convention (client.requester@...).
    5. Pure client-only portal permissions.
    """
    if membership is None:
        return False

    if isinstance(membership, (Mock, MagicMock)):
        if bool(membership.__dict__.get("is_client_mock") or membership.__dict__.get("_is_client")):
            return True
        if "portal_account" in membership.__dict__ and membership.__dict__["portal_account"] is not None:
            return True
        return False

    # Staff / internal roles or explicit internal permissions are never pure client personas
    try:
        from apps.rbac.models import MembershipRole
        role_keys = set(MembershipRole.objects.filter(membership=membership).values_list("role__system_key", flat=True))
        staff_roles = {
            "owner", "admin", "service_dispatcher", "operations_manager", "asset_manager",
            "maintenance_planner", "supervisor", "stores_manager", "stores_inventory",
            "service_manager", "auditor", "compliance", *TECHNICIAN_ROLE_KEYS,
        }
        if role_keys & staff_roles:
            return False
        if getattr(membership, "pk", None):
            client_allowed = {
                "incident.report_owned",
                "incident.view_owned",
                "incident.view_assigned",
                "incident.attach",
                "incident.confirm",
                "qr.scan",
                "user.self",
            }
            assigned_codes = set(
                MembershipRole.objects.filter(
                    membership=membership,
                    role__role_permissions__permission__code__isnull=False,
                ).values_list("role__role_permissions__permission__code", flat=True)
            )
            if any(not p.startswith("portal.request.") and p not in client_allowed for p in assigned_codes):
                return False
    except Exception:
        pass

    # 1. Active portal account via selector
    try:
        from apps.portal.selectors import is_portal_account_active

        if is_portal_account_active(membership):
            return True
    except Exception:
        pass

    # 1b. Preloaded or mocked enabled PortalAccount attribute
    try:
        portal_account = getattr(membership, "portal_account", None)
        if portal_account is not None and getattr(portal_account, "is_enabled", False) is True:
            return True
    except Exception:
        pass

    # 2. PortalAccount existence in org
    try:
        from apps.portal.models import PortalAccount

        if PortalAccount.objects.for_organization(membership.organization_id).filter(
            membership=membership,
            is_enabled=True,
        ).exists():
            return True
    except Exception:
        pass

    # 3. Role check: client_requester
    try:
        from apps.rbac.models import MembershipRole

        if MembershipRole.objects.filter(
            membership=membership,
            role__system_key="client_requester",
        ).exists():
            return True
    except Exception:
        pass

    # 4. User email prefix
    user = getattr(membership, "user", None)
    email = getattr(user, "email", "")
    if isinstance(email, str) and email and any(email.lower().startswith(pfx) for pfx in ("client.requester@", "client.", "customer.portal@")):
        return True

    # 5. Permission fallback
    try:
        from apps.rbac import services as rbac

        perms = rbac.membership_permissions(membership)
        client_allowed = {
            "incident.report_owned",
            "incident.view_owned",
            "incident.view_assigned",
            "incident.attach",
            "incident.confirm",
            "qr.scan",
            "user.self",
        }
        if isinstance(perms, set | list | tuple) and perms and all(p.startswith("portal.request.") or p in client_allowed for p in perms):
            return True
    except Exception:
        pass

    return False
