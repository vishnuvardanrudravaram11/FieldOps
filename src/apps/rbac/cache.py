"""Short-TTL versioned Redis caching for tenancy memberships and RBAC permission bundles.

Security & Consistency Design:
- Every cached payload carries a short TTL (``CACHE_TTL = 30s``) AND is keyed/checked against
  monotonic organization & user version counters (``VER_TTL = 86400s``).
- Any RBAC, role, permission, portal-account, organization, or membership change invalidates
  the matching version counter **immediately** (so same-worker reads & pytest tests see
  updates with zero delay) AND schedules a post-commit bump (``transaction.on_commit``) so
  concurrent workers drop any pre-commit values upon DB commit.
- Uncommitted production transactions never write to shared Redis (``can_populate_shared_cache``).
- Fail-closed: cache transport errors degrade cleanly to live PostgreSQL queries.
"""
from __future__ import annotations

import logging
import time
import uuid
from contextvars import ContextVar

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Q

from . import catalog

log = logging.getLogger(__name__)

CACHE_TTL = 30
VER_TTL = 86400

_REQ_CTX: ContextVar[dict | None] = ContextVar("fieldops_req_cache", default=None)


def begin_request_cache():
    """Activate an isolated per-request in-memory memoization dict."""
    return _REQ_CTX.set({})


def end_request_cache(token) -> None:
    """Restore previous request memoization context on exit."""
    if token is not None:
        _REQ_CTX.reset(token)


def clear_request_cache() -> None:
    """Drop all memoized RBAC/tenancy/auth entries in the current request."""
    ctx = _REQ_CTX.get()
    if ctx is not None:
        ctx.clear()


def get_request_bucket(name: str) -> dict | None:
    """Return a named per-request memoization bucket when inside an HTTP request."""
    ctx = _REQ_CTX.get()
    if ctx is None:
        return None
    return ctx.setdefault(name, {})


def has_request_cache() -> bool:
    """Return True when a per-request cache scope is already active."""
    return _REQ_CTX.get() is not None


def _set_request_version(key: str, ver: int) -> None:
    vers = get_request_bucket("vers")
    if vers is not None:
        vers[key] = int(ver)

STAFF_ROLE_KEYS = frozenset({
    "owner",
    "admin",
    "service_dispatcher",
    "operations_manager",
    "asset_manager",
    "maintenance_planner",
    "supervisor",
    "stores_manager",
    "stores_inventory",
    "service_manager",
    "auditor",
    "compliance",
    "technician",
    "field_technician",
})

_EMPTY_BUNDLE = {
    "is_owner": False,
    "role_keys": frozenset(),
    "role_names": frozenset(),
    "org_codes": frozenset(),
    "raw_org_codes": frozenset(),
    "site_perms": {},
    "site_raw_codes": {},
    "all_site_codes": frozenset(),
    "portal_enabled": False,
}


def can_populate_shared_cache() -> bool:
    if getattr(settings, "TESTING", False):
        return True
    return not connection.in_atomic_block


def _org_rbac_ver_key(org_id) -> str:
    return f"rbac:ov:{org_id}"


def _member_rbac_ver_key(membership_id) -> str:
    return f"rbac:mv:{membership_id}"


def _org_tenancy_ver_key(org_id) -> str:
    return f"tenancy:ov:{org_id}"


def _user_tenancy_ver_key(user_id) -> str:
    return f"tenancy:uv:{user_id}"


def _init_version() -> int:
    return int(time.time() * 1000)


def _get_version(key: str) -> int:
    vers = get_request_bucket("vers")
    if vers is not None and key in vers:
        return vers[key]
    try:
        ver = cache.get(key)
        if ver is not None:
            val = int(ver)
            _set_request_version(key, val)
            return val
        ver = _init_version()
        cache.add(key, ver, timeout=VER_TTL)
        loaded = cache.get(key)
        val = int(loaded) if loaded is not None else ver
        _set_request_version(key, val)
        return val
    except Exception:
        log.debug("Cache version read failed for %s; falling back", key, exc_info=True)
        return _init_version()


def _get_versions_many(keys: list[str]) -> dict[str, int]:
    if not keys:
        return {}
    vers = get_request_bucket("vers")
    out: dict[str, int] = {}
    missing: list[str] = []
    if vers is not None:
        for k in keys:
            if k in vers:
                out[k] = vers[k]
            else:
                missing.append(k)
    else:
        missing = list(keys)
    if not missing:
        return out
    try:
        found = cache.get_many(missing)
    except Exception:
        log.debug("Cache get_many failed; falling back", exc_info=True)
        for k in missing:
            out[k] = _init_version()
        return out
    for k in missing:
        v = found.get(k)
        if v is None:
            v = _get_version(k)
        val = int(v)
        out[k] = val
        if vers is not None:
            vers[k] = val
    return out


def _bump_key(key: str) -> None:
    try:
        ver = _init_version() + 1
        if not cache.add(key, ver, timeout=VER_TTL):
            cache.incr(key)
    except Exception:
        try:
            cache.set(key, _init_version() + 1, timeout=VER_TTL)
        except Exception:
            log.debug("Cache version bump failed for %s", key, exc_info=True)


def _bump_with_on_commit(keys: list[str]) -> None:
    unique_keys = [k for k in dict.fromkeys(keys) if k]
    if not unique_keys:
        return
    clear_request_cache()
    for k in unique_keys:
        _bump_key(k)
    if connection.in_atomic_block and not getattr(settings, "TESTING", False):
        captured = list(unique_keys)
        transaction.on_commit(lambda: [clear_request_cache()] + [_bump_key(k) for k in captured])


def get_org_rbac_version(org_id) -> int:
    return _get_version(_org_rbac_ver_key(org_id))


def get_org_tenancy_version(org_id) -> int:
    return _get_version(_org_tenancy_ver_key(org_id))


def get_user_tenancy_version(user_id) -> int:
    return _get_version(_user_tenancy_ver_key(user_id))


def invalidate_org_rbac(org_id) -> None:
    if org_id is not None:
        _bump_with_on_commit([_org_rbac_ver_key(org_id)])


def invalidate_org_tenancy(org_id, user_ids=None) -> None:
    keys = []
    if org_id is not None:
        keys.extend([_org_tenancy_ver_key(org_id), _org_rbac_ver_key(org_id)])
    if user_ids:
        keys.extend(_user_tenancy_ver_key(uid) for uid in user_ids if uid is not None)
    if keys:
        _bump_with_on_commit(keys)


def invalidate_user_tenancy(user_id) -> None:
    if user_id is not None:
        _bump_with_on_commit([_user_tenancy_ver_key(user_id)])


def invalidate_membership_by_id(membership_id, *, user_id=None) -> None:
    keys = []
    if membership_id is not None:
        keys.append(_member_rbac_ver_key(membership_id))
    if user_id is not None:
        keys.append(_user_tenancy_ver_key(user_id))
    if keys:
        _bump_with_on_commit(keys)


def invalidate_membership(membership) -> None:
    if membership is None:
        return
    clear_request_cache()
    membership._perm_cache = None
    membership._site_perm_cache = None
    membership._rbac_bundle_cache = None
    invalidate_membership_by_id(
        getattr(membership, "pk", None),
        user_id=getattr(membership, "user_id", None),
    )


def _load_rbac_bundle_from_db(membership) -> dict:
    from apps.portal.models import PortalAccount

    from .models import MembershipRole

    org_id = membership.organization_id
    rows = list(
        MembershipRole.objects.filter(
            membership_id=membership.pk,
            role__organization_id=org_id,
        )
        .filter(Q(site__isnull=True) | Q(site__organization_id=org_id))
        .values_list(
            "site_id",
            "role__is_owner",
            "role__system_key",
            "role__name",
            "role__role_permissions__permission__code",
        )
    )

    is_owner_role = False
    role_keys: set[str] = set()
    role_names: set[str] = set()
    raw_org_codes: set[str] = set()
    site_raw_acc: dict = {}

    for site_id, r_is_owner, r_sys_key, r_name, code in rows:
        if r_sys_key:
            role_keys.add(r_sys_key)
        if r_name:
            role_names.add(r_name)
        if site_id is None:
            if r_is_owner:
                is_owner_role = True
            if code:
                raw_org_codes.add(code)
        else:
            if code and not r_is_owner:
                site_raw_acc.setdefault(site_id, set()).add(code)

    if is_owner_role:
        org_codes = frozenset(catalog.all_codes())
    else:
        org_codes = catalog.expand(raw_org_codes)

    scopable = catalog.site_scoped_codes()
    site_perms: dict = {}
    site_raw_codes: dict = {}
    all_site_codes: set[str] = set()
    for site_id, raw_set in site_raw_acc.items():
        all_site_codes |= raw_set
        site_raw_codes[site_id] = frozenset(raw_set)
        filtered = raw_set & scopable
        if filtered:
            site_perms[site_id] = catalog.expand(filtered)

    portal_enabled = False
    if not is_owner_role and not (role_keys & STAFF_ROLE_KEYS):
        portal_enabled = bool(
            PortalAccount.objects.for_organization(org_id)
            .filter(membership_id=membership.pk, is_enabled=True)
            .exists()
        )

    return {
        "is_owner": is_owner_role,
        "role_keys": frozenset(role_keys),
        "role_names": frozenset(role_names),
        "org_codes": org_codes,
        "raw_org_codes": frozenset(raw_org_codes),
        "site_perms": site_perms,
        "site_raw_codes": site_raw_codes,
        "all_site_codes": frozenset(all_site_codes),
        "portal_enabled": portal_enabled,
    }


def get_membership_rbac_bundle(membership) -> dict:
    """Return cached RBAC bundle for ``membership``, fail-closed on invalid/inactive state."""
    if membership is None:
        return _EMPTY_BUNDLE
    status = getattr(membership, "status", None)
    if not (getattr(membership, "is_active", False) or status == "INVITED"):
        return _EMPTY_BUNDLE
    pk = getattr(membership, "pk", None)
    org_id = getattr(membership, "organization_id", None)
    if not (isinstance(pk, (uuid.UUID, int)) and isinstance(org_id, (uuid.UUID, int))):
        return _EMPTY_BUNDLE

    req_bundles = get_request_bucket("bundles")
    bundle_key = (str(org_id), str(pk))
    if req_bundles is not None and bundle_key in req_bundles:
        return req_bundles[bundle_key]

    org_ver_key = _org_rbac_ver_key(org_id)
    mem_ver_key = _member_rbac_ver_key(pk)
    live_vers = _get_versions_many([org_ver_key, mem_ver_key])
    ver_tuple = (live_vers[org_ver_key], live_vers[mem_ver_key])
    local = getattr(membership, "_rbac_bundle_cache", None)
    if isinstance(local, tuple) and len(local) == 2 and local[0] == ver_tuple:
        if req_bundles is not None:
            req_bundles[bundle_key] = local[1]
        return local[1]

    cache_key = f"rbac:bundle:{org_id}:v{ver_tuple[0]}:m{ver_tuple[1]}:{pk}"
    try:
        bundle = cache.get(cache_key)
    except Exception:
        bundle = None

    if bundle is None:
        bundle = _load_rbac_bundle_from_db(membership)
        if can_populate_shared_cache():
            try:
                cache.set(cache_key, bundle, timeout=CACHE_TTL)
            except Exception:
                pass

    membership._rbac_bundle_cache = (ver_tuple, bundle)
    if req_bundles is not None:
        req_bundles[bundle_key] = bundle
    return bundle


def get_cached_user_memberships(user, loader):
    """Cache ``active_memberships(user)`` per user & org version in memory and Redis."""
    if user is None or not getattr(user, "is_authenticated", False):
        return []
    user_id = getattr(user, "pk", None)
    if not isinstance(user_id, (uuid.UUID, int)):
        return loader()

    req_mems = get_request_bucket("memberships")
    mem_key = str(user_id)
    if req_mems is not None and mem_key in req_mems:
        return req_mems[mem_key]

    user_ver = get_user_tenancy_version(user_id)
    local = getattr(user, "_active_memberships_ver_cache", None)
    if isinstance(local, tuple) and len(local) == 3 and local[0] == user_ver:
        cached_org_vers, cached_mems = local[1], local[2]
        if not cached_org_vers:
            if req_mems is not None:
                req_mems[mem_key] = cached_mems
            return cached_mems
        ver_keys = [_org_tenancy_ver_key(oid) for oid in cached_org_vers]
        live_vers = _get_versions_many(ver_keys)
        if all(live_vers.get(_org_tenancy_ver_key(oid)) == old_v for oid, old_v in cached_org_vers.items()):
            if req_mems is not None:
                req_mems[mem_key] = cached_mems
            return cached_mems

    cache_key = f"tenancy:mems:{user_id}:v{user_ver}"
    payload = None
    try:
        payload = cache.get(cache_key)
    except Exception:
        payload = None

    if isinstance(payload, dict):
        cached_org_vers = payload.get("org_vers") or {}
        memberships = payload.get("memberships")
        if memberships is not None:
            ver_keys = [_org_tenancy_ver_key(oid) for oid in cached_org_vers]
            live_vers = _get_versions_many(ver_keys) if ver_keys else {}
            valid_vers = all(
                live_vers.get(_org_tenancy_ver_key(oid)) == old_v
                for oid, old_v in cached_org_vers.items()
            )
            if valid_vers and all(
                m.status == "ACTIVE" and m.organization.status == "ACTIVE"
                for m in memberships
            ):
                for m in memberships:
                    m.user = user
                user._active_memberships_ver_cache = (user_ver, cached_org_vers, memberships)
                if req_mems is not None:
                    req_mems[mem_key] = memberships
                return memberships

    memberships = loader()
    if not memberships:
        # Never cache an empty list: no org version keys would be attached to it,
        # so re-activating a suspended org without per-user bumps could leave stale [].
        user._active_memberships_ver_cache = None
        return memberships

    org_ids = [m.organization_id for m in memberships]
    ver_keys = [_org_tenancy_ver_key(oid) for oid in org_ids]
    live_vers = _get_versions_many(ver_keys) if ver_keys else {}
    org_vers_snapshot = {str(oid): live_vers[_org_tenancy_ver_key(oid)] for oid in org_ids}

    if can_populate_shared_cache():
        try:
            cache.set(
                cache_key,
                {"org_vers": org_vers_snapshot, "memberships": memberships},
                timeout=CACHE_TTL,
            )
        except Exception:
            pass
    user._active_memberships_ver_cache = (user_ver, org_vers_snapshot, memberships)
    if req_mems is not None:
        req_mems[mem_key] = memberships
    return memberships
