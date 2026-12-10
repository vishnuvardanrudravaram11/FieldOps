"""Short-TTL versioned Redis read cache for tenant JSON APIs and heavy aggregations.

Security & Consistency Guarantees:
- Disabled cleanly when ``settings.READ_CACHE_ENABLED`` is False.
- API HTTP responses are looked up and stored ONLY AFTER DRF ``initial()``
  (authentication, active-organization resolution, RBAC permission checks, client
  persona guards, and throttles) has succeeded. Unauthorized (401/403) and
  throttled (429) callers never read cached payloads.
- Cache keys always include ``org_id``, ``membership_id``, live version counters
  (``biz``/``audit`` data version, RBAC org/membership versions, global user/permission
  versions), request path, and canonical sorted query parameters.
- Domain separation: ``audit.AuditLog`` writes bump only ``org_audit_ver`` so logins
  and security log writes never evict business data caches, while audit endpoints
  still reflect new events immediately.
- Mutations invalidate version keys immediately and schedule ``transaction.on_commit``
  bumps (via ``apps.rbac.cache`` helpers); uncommitted production transactions
  never populate shared cache entries.
"""
from __future__ import annotations

import hashlib
import logging
from contextvars import ContextVar

from django.conf import settings
from django.core.cache import cache
from django.db.models.signals import m2m_changed, post_delete, post_save
from django.http import HttpResponse
from rest_framework.response import Response as DRFResponse

from apps.rbac import cache as rbac_cache

log = logging.getLogger(__name__)

MAX_CACHED_BYTES = 512 * 1024  # Never store >512 KB payloads in Redis

# Models whose writes are operational/auth telemetry rather than tenant business state.
_IGNORED_MODELS = frozenset({
    ("accounts", "user"),  # handled explicitly in accounts.signals skipping last_login-only saves
    ("axes", "accessattempt"),
    ("axes", "accessfailurelog"),
    ("axes", "accesslog"),
    ("contenttypes", "contenttype"),
    ("core", "documentsequence"),
    ("migrations", "migration"),
    ("sessions", "session"),
    ("token_blacklist", "blacklistedtoken"),
    ("token_blacklist", "outstandingtoken"),
})

_DEFAULT_SKIP_ACTIONS = frozenset({"export", "download", "evidence", "resolve"})

_REQ_MUT_FLAG: ContextVar[list[bool] | None] = ContextVar("fieldops_rc_mut_flag", default=None)
_SIGNALS_INSTALLED = False


def begin_request_mutation_tracking():
    """Bind a per-request mutable flag so post-render callbacks see in-request writes accurately."""
    flag = [False]
    token = _REQ_MUT_FLAG.set(flag)
    return token, flag


def end_request_mutation_tracking(state) -> None:
    if state is not None:
        token, _ = state
        _REQ_MUT_FLAG.reset(token)


def current_request_mutation_flag() -> list[bool] | None:
    return _REQ_MUT_FLAG.get()


def is_enabled() -> bool:
    """Return True only when READ_CACHE_ENABLED is active."""
    return bool(getattr(settings, "READ_CACHE_ENABLED", False))


def get_ttl() -> int:
    """Configured short TTL in seconds for cached read payloads."""
    try:
        return max(1, int(getattr(settings, "READ_CACHE_TTL", 25)))
    except (TypeError, ValueError):
        return 25


def _org_biz_ver_key(org_id) -> str:
    return f"rc:org:{org_id}:biz"


def _org_audit_ver_key(org_id) -> str:
    return f"rc:org:{org_id}:audit"


def _global_user_ver_key() -> str:
    return "rc:global:user"


def _global_perm_ver_key() -> str:
    return "rc:global:perm"


def _mark_mutated() -> None:
    flag = _REQ_MUT_FLAG.get()
    if flag is not None:
        flag[0] = True


def bump_org_data_version(org_id, *, audit_only: bool = False) -> None:
    """Invalidate organization read caches immediately and post-commit."""
    if org_id is None:
        return
    _mark_mutated()
    key = _org_audit_ver_key(org_id) if audit_only else _org_biz_ver_key(org_id)
    rbac_cache._bump_with_on_commit([key])


def bump_global_user_version() -> None:
    """Invalidate cached responses globally when non-last_login User fields change."""
    _mark_mutated()
    rbac_cache._bump_with_on_commit([_global_user_ver_key()])


def bump_global_perm_version() -> None:
    """Invalidate cached responses globally when global Permission definitions change."""
    _mark_mutated()
    rbac_cache._bump_with_on_commit([_global_perm_ver_key()])


def get_org_biz_version(org_id) -> int:
    """Fetch monotonic business-data version counter for an organization."""
    return rbac_cache._get_versions_many([_org_biz_ver_key(org_id)])[_org_biz_ver_key(org_id)]


def _resolve_org_id(instance):
    org_id = getattr(instance, "organization_id", None)
    if org_id is not None:
        return org_id
    label = instance._meta.label_lower
    if label == "tenancy.organization":
        return getattr(instance, "pk", None)
    if label == "rbac.rolepermission":
        role = getattr(instance, "role", None)
        if role is not None:
            return getattr(role, "organization_id", None)
        role_id = getattr(instance, "role_id", None)
        if role_id is not None:
            from apps.rbac.models import Role
            return Role.objects.filter(pk=role_id).values_list("organization_id", flat=True).first()
    if label == "rbac.membershiprole":
        mem = getattr(instance, "membership", None)
        if mem is not None:
            return getattr(mem, "organization_id", None)
        mem_id = getattr(instance, "membership_id", None)
        if mem_id is not None:
            from apps.tenancy.models import Membership
            return Membership.objects.filter(pk=mem_id).values_list("organization_id", flat=True).first()
    return None


def _on_model_mutation(sender, instance, **kwargs) -> None:
    if not is_enabled() or instance is None:
        return
    meta = getattr(sender, "_meta", None) or getattr(instance, "_meta", None)
    if meta is None:
        return
    pair = (meta.app_label, meta.model_name)
    if pair in _IGNORED_MODELS:
        return
    if pair == ("rbac", "permission"):
        bump_global_perm_version()
        return
    org_id = _resolve_org_id(instance)
    if org_id is None:
        return
    bump_org_data_version(org_id, audit_only=(pair == ("audit", "auditlog")))


def _on_m2m_change(sender, instance, action, model, pk_set, **kwargs) -> None:
    if action not in ("post_add", "post_remove", "post_clear"):
        return
    if not is_enabled() or instance is None:
        return
    org_id = _resolve_org_id(instance)
    if org_id is not None:
        bump_org_data_version(org_id)


def install_signal_handlers() -> None:
    """Connect global save/delete/m2m invalidation handlers idempotently."""
    global _SIGNALS_INSTALLED
    if _SIGNALS_INSTALLED:
        return
    post_save.connect(_on_model_mutation, dispatch_uid="core_read_cache_save")
    post_delete.connect(_on_model_mutation, dispatch_uid="core_read_cache_delete")
    m2m_changed.connect(_on_m2m_change, dispatch_uid="core_read_cache_m2m")
    _SIGNALS_INSTALLED = True


def _resolve_domain(view) -> str:
    action = getattr(view, "action", None)
    domain_map = getattr(view, "read_cache_domain_actions", None)
    if domain_map and action in domain_map:
        return domain_map[action]
    return getattr(view, "read_cache_domain", "biz")


def is_cacheable_view(view, request) -> bool:
    """Check whether this DRF GET request is eligible for short-TTL JSON caching."""
    if not is_enabled():
        return False
    if request.method != "GET":
        return False
    if getattr(view, "skip_read_cache", False):
        return False
    action = getattr(view, "action", None)
    skip_actions = getattr(view, "skip_read_cache_actions", _DEFAULT_SKIP_ACTIONS)
    if action and action in skip_actions:
        return False
    membership = getattr(request, "membership", None)
    org = getattr(request, "organization", None)
    if membership is None or org is None:
        return False
    renderer = getattr(request, "accepted_renderer", None)
    if renderer is not None and getattr(renderer, "format", "json") != "json":
        return False
    return True


def build_api_cache_key(view, request) -> str:
    """Compute a tenant-, member-, RBAC-, and query-isolated cache key."""
    org_id = request.organization.pk
    mem_id = request.membership.pk
    domain = _resolve_domain(view)

    data_ver_key = _org_audit_ver_key(org_id) if domain == "audit" else _org_biz_ver_key(org_id)
    ov_key = rbac_cache._org_rbac_ver_key(org_id)
    mv_key = rbac_cache._member_rbac_ver_key(mem_id)
    uv_key = _global_user_ver_key()
    pv_key = _global_perm_ver_key()

    vers = rbac_cache._get_versions_many([data_ver_key, ov_key, mv_key, uv_key, pv_key])

    raw_path = request._request.path
    query_items = tuple(sorted((k, tuple(vals)) for k, vals in request.query_params.lists()))
    ver_tag = getattr(request, "version", "") or ""
    canonical = repr((str(org_id), str(mem_id), domain, ver_tag, raw_path, query_items))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]

    return (
        f"rc:api:{domain}:{org_id}:{mem_id}:"
        f"d{vers[data_ver_key]}:o{vers[ov_key]}:m{vers[mv_key]}:u{vers[uv_key]}:p{vers[pv_key]}:{digest}"
    )


def lookup_api_response(view, request) -> tuple[HttpResponse | None, str | None]:
    """Return ``(cached_HttpResponse, cache_key)``; never raises on cache transport issues."""
    try:
        cache_key = build_api_cache_key(view, request)
    except Exception:
        log.debug("Read cache key computation failed; bypassing", exc_info=True)
        return None, None

    try:
        entry = cache.get(cache_key)
    except Exception:
        log.debug("Read cache lookup failed; falling back to view", exc_info=True)
        return None, cache_key

    if isinstance(entry, tuple) and len(entry) == 2:
        body_bytes, content_type = entry
        if isinstance(body_bytes, (bytes, bytearray)) and isinstance(content_type, str):
            resp = HttpResponse(bytes(body_bytes), content_type=content_type, status=200)
            resp._read_cache_hit = True
            return resp, cache_key
    return None, cache_key


def _store_rendered_response(cache_key: str, rendered_resp: HttpResponse, mut_flag: list[bool] | None = None) -> None:
    if not is_enabled() or not rbac_cache.can_populate_shared_cache():
        return
    if mut_flag is not None and mut_flag[0]:
        return
    if getattr(rendered_resp, "status_code", None) != 200:
        return
    if getattr(rendered_resp, "streaming", False):
        return
    cache_ctrl = (rendered_resp.get("Cache-Control") or "").lower()
    if "no-store" in cache_ctrl:
        return
    content_type = rendered_resp.get("Content-Type") or "application/json"
    if "application/json" not in content_type.lower():
        return
    body = bytes(rendered_resp.content)
    if len(body) > MAX_CACHED_BYTES:
        return
    try:
        cache.set(cache_key, (body, content_type), timeout=get_ttl())
    except Exception:
        log.debug("Read cache store failed for %s", cache_key, exc_info=True)


def schedule_store_api_response(cache_key: str, response, mut_flag: list[bool] | None = None) -> None:
    """Store 200 OK JSON responses once rendered unless disabled or mutated in-request."""
    if not cache_key or getattr(response, "status_code", None) != 200:
        return
    if getattr(response, "streaming", False) or getattr(response, "_read_cache_hit", False):
        return
    if isinstance(response, DRFResponse):
        response.add_post_render_callback(lambda r: _store_rendered_response(cache_key, r, mut_flag))
    elif isinstance(response, HttpResponse):
        _store_rendered_response(cache_key, response, mut_flag)
