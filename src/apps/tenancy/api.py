"""DRF building blocks for tenant isolation + backend RBAC.

Every tenant API view mixes in ``TenantAPIMixin`` and declares which permission each action needs:

    class FooViewSet(TenantAPIMixin, viewsets.ModelViewSet):
        permission_map = {"list": "foo.view", "create": "foo.create", ...}

An action with no mapping is DENIED (fail closed).
"""
from django.conf import settings
from rest_framework import permissions
from rest_framework.exceptions import (
    MethodNotAllowed as DRFMethodNotAllowed,
)
from rest_framework.exceptions import (
    PermissionDenied as DRFPermissionDenied,
)

from apps.core import read_cache, tenant
from apps.core.exceptions import PermissionDenied as DomainPermissionDenied
from apps.rbac import cache as rbac_cache
from apps.rbac import services as rbac

from . import selectors

MEMBER_ONLY = "__member__"  # pseudo-permission: any ACTIVE member, for strictly self-scoped data


class TenantAPIMixin:
    """Resolves + verifies the active membership right after authentication and binds the tenant context."""

    permission_map: dict[str, str] = {}
    required_permission: str | None = None

    def dispatch(self, request, *args, **kwargs):
        token = None if rbac_cache.has_request_cache() else rbac_cache.begin_request_cache()
        rc_token = read_cache.begin_request_mutation_tracking()
        try:
            return super().dispatch(request, *args, **kwargs)
        finally:
            read_cache.end_request_mutation_tracking(rc_token)
            rbac_cache.end_request_cache(token)

    def initial(self, request, *args, **kwargs):
        method = request.method.lower()
        if method != "options":
            if getattr(self, "action_map", None):
                if method not in self.action_map:
                    raise DRFMethodNotAllowed(request.method)
            else:
                allowed = {m.lower() for m in self.allowed_methods}
                if method not in allowed:
                    raise DRFMethodNotAllowed(request.method)
        super().initial(request, *args, **kwargs)
        if read_cache.is_cacheable_view(self, request):
            hit_response, cache_key = read_cache.lookup_api_response(self, request)
            if hit_response is not None:
                # Bind pre-rendered JSON HttpResponse only after auth, tenancy, RBAC, and throttles pass.
                setattr(self, method, lambda req, *a, **kw: hit_response)
            elif cache_key:
                request._read_cache_store_info = (cache_key, read_cache.current_request_mutation_flag())

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        store_info = getattr(request, "_read_cache_store_info", None)
        if store_info and not getattr(response, "_read_cache_hit", False):
            cache_key, mut_flag = store_info
            read_cache.schedule_store_api_response(cache_key, response, mut_flag)
        return response

    def get_permissions(self):
        return [permissions.IsAuthenticated(), HasOrgPermission()]

    def perform_authentication(self, request):
        super().perform_authentication(request)  # populates request.user (JWT / session)
        request.membership = None
        request.organization = None
        user = request.user
        if not user.is_authenticated:
            return
        header = request.headers.get(settings.ORGANIZATION_HEADER)
        try:
            membership = selectors.resolve_membership(
                user, org_key=header, session_org_id=request.session.get(selectors.SESSION_KEY)
                if hasattr(request, "session") and not header else None,
            )
        except DomainPermissionDenied as exc:
            raise DRFPermissionDenied(exc.message, code=exc.code) from exc
        if membership is not None:
            request.membership = membership
            request.organization = membership.organization
            tenant.set_current(membership.organization)

    def get_required_permission(self) -> str | None:
        action = getattr(self, "action", None) or self.request.method.lower()
        # an action may map per HTTP method ("documents:post") when GET and POST need different permissions
        method_key = f"{action}:{self.request.method.lower()}"
        if method_key in self.permission_map:
            return self.permission_map[method_key]
        return self.permission_map.get(action, self.required_permission if not self.permission_map else None)


class HasOrgPermission(permissions.BasePermission):
    message = "You do not have permission to perform this action."

    def has_permission(self, request, view):
        if request.method == "OPTIONS" or getattr(view, "action", None) == "metadata":
            return True
        membership = getattr(request, "membership", None)
        if membership is None:
            self.message = "Select an organization (X-Organization header) with an active membership."
            raise DRFPermissionDenied(self.message, code="organization_required")
        code = view.get_required_permission()
        if code is None:
            return False  # unmapped action -> deny
        if code == MEMBER_ONLY:
            return membership.is_active  # self-scoped resources (own notifications)
        if isinstance(code, (tuple, list, set)):
            if not any(rbac.catalog.is_registered(c) for c in code):
                return False
        elif not rbac.catalog.is_registered(code):
            return False
        from apps.ui.utils import is_client_membership
        if is_client_membership(membership):
            # Client persona isolation
            if request.path.startswith(("/api/v1/portal/", "/api/v1/portal-accounts/")):
                if code == MEMBER_ONLY:
                    return membership.is_active
                if isinstance(code, (tuple, list, set)):
                    return any(rbac.has_permission_anywhere(membership, c) for c in code)
                return rbac.has_permission_anywhere(membership, code)

            # Allowed self-service or client incident reporting paths outside /api/v1/portal/
            client_allowed_prefixes = (
                "/api/v1/auth/",
                "/api/v1/workspace/profile/",
                "/api/v1/notifications/",
            )
            if any(request.path.startswith(pfx) for pfx in client_allowed_prefixes):
                if code == MEMBER_ONLY:
                    return membership.is_active
                if isinstance(code, (tuple, list, set)):
                    return any(rbac.has_permission_anywhere(membership, c) for c in code)
                return rbac.has_permission_anywhere(membership, code)

            client_incident_paths = (
                "/api/v1/service-requests",
                "/service-requests",
                "/api/v1/requests",
                "/requests",
            )
            client_incident_perms = {
                "incident.view", "incident.view_assigned", "incident.view_owned",
                "incident.report_owned", "incident.attach", "incident.confirm",
                "incident.create",
            }
            is_client_incident = (
                any(request.path.startswith(p) for p in client_incident_paths)
                and (
                    code in client_incident_perms
                    or (isinstance(code, (tuple, list, set)) and any(c in client_incident_perms for c in code))
                )
            )
            if is_client_incident:
                if isinstance(code, (tuple, list, set)):
                    return any(rbac.has_permission_anywhere(membership, c) for c in code)
                return rbac.has_permission_anywhere(membership, code)

            # All other paths (e.g. /users/, /audit-logs/, /roles/, /warehouses/, /assets/, /work-orders/)
            # are strictly forbidden to client personas (DEF-016, DEF-017, DEF-018, DEF-019).
            return False
        if code == MEMBER_ONLY:
            return membership.is_active  # self-scoped resources (own notifications)
        if isinstance(code, (tuple, list, set)):
            return any(rbac.has_permission_anywhere(membership, c) for c in code)
        return rbac.has_permission_anywhere(membership, code)


class PlatformAPIMixin:
    """Platform (Super Admin) API: PLATFORM tenant mode, platform admins only. No tenant data permissions."""

    def initial(self, request, *args, **kwargs):
        """Check HTTP method before permission classes — returns 405 before 403."""
        method = request.method.lower()
        if method != "options":
            if getattr(self, "action_map", None):
                if method not in self.action_map:
                    raise DRFMethodNotAllowed(request.method)
            else:
                allowed = {m.lower() for m in self.allowed_methods}
                if method not in allowed:
                    raise DRFMethodNotAllowed(request.method)
        super().initial(request, *args, **kwargs)

    def get_permissions(self):
        return [permissions.IsAuthenticated(), IsPlatformAdmin()]

    def perform_authentication(self, request):
        super().perform_authentication(request)
        if request.user.is_authenticated and (
            getattr(request.user, "is_platform_admin", False) or request.user.is_superuser
        ):
            tenant.set_current(tenant.PLATFORM)


class IsPlatformAdmin(permissions.BasePermission):
    message = "Platform administrator access required."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and (getattr(request.user, "is_platform_admin", False) or request.user.is_superuser)
        )
