import time

from django.core.cache import cache

# Default fallback matching 15 minutes access / 1 day refresh when SIMPLE_JWT lifetimes are unset
JWT_REVOCATION_TIMEOUT = 900
REFRESH_REVOCATION_TIMEOUT = 86400


def get_jwt_revocation_timeout() -> int:
    """Return configured access token lifetime in seconds for JTI blacklist TTL."""
    from django.conf import settings

    simple_jwt = getattr(settings, "SIMPLE_JWT", {}) or {}
    lifetime = simple_jwt.get("ACCESS_TOKEN_LIFETIME")
    if lifetime is not None and hasattr(lifetime, "total_seconds"):
        return max(1, int(lifetime.total_seconds()))
    if isinstance(lifetime, (int, float)) and lifetime > 0:
        return int(lifetime)
    return JWT_REVOCATION_TIMEOUT


def get_refresh_revocation_timeout() -> int:
    """Return configured refresh token lifetime in seconds for user-level revocation TTL."""
    from django.conf import settings

    simple_jwt = getattr(settings, "SIMPLE_JWT", {}) or {}
    lifetime = simple_jwt.get("REFRESH_TOKEN_LIFETIME")
    if lifetime is not None and hasattr(lifetime, "total_seconds"):
        return max(1, int(lifetime.total_seconds()))
    if isinstance(lifetime, (int, float)) and lifetime > 0:
        return int(lifetime)
    return REFRESH_REVOCATION_TIMEOUT


def revoke_token_jti(jti: str, timeout: int | None = None) -> None:
    """Blacklist an individual access token's JTI in cache for its remaining lifetime."""
    if jti:
        from apps.rbac import cache as rbac_cache

        rbac_cache.clear_request_cache()
        effective_timeout = get_jwt_revocation_timeout() if timeout is None else timeout
        cache.set(f"jwt_revoked:jti:{jti}", True, timeout=effective_timeout)


def is_jti_revoked(jti: str) -> bool:
    """Return True if the specific access token JTI has been blacklisted."""
    if not jti:
        return False
    return bool(cache.get(f"jwt_revoked:jti:{jti}"))


def _auth_user_ver_key(user_id) -> str:
    return f"auth:uv:{user_id}"


def _auth_user_obj_key(user_id, ver: int) -> str:
    return f"auth:user:{user_id}:v{ver}"


def invalidate_user_auth_cache(user_id) -> None:
    """Bump user auth version immediately and post-commit so cached User objects drop right away."""
    if not user_id:
        return
    from apps.rbac import cache as rbac_cache

    rbac_cache._bump_with_on_commit([_auth_user_ver_key(user_id)])


def revoke_user_tokens(user_id, timeout: int | None = None) -> None:
    """Record revocation timestamp for a user so all previously issued access and refresh tokens are invalid."""
    if user_id:
        from apps.rbac import cache as rbac_cache

        rbac_cache.clear_request_cache()
        effective_timeout = get_refresh_revocation_timeout() if timeout is None else timeout
        cache.set(f"jwt_revoked:user:{user_id}", time.time(), timeout=effective_timeout)
        invalidate_user_auth_cache(user_id)


def revoke_all_user_credentials(user, *, clear_sessions: bool = True) -> None:
    """Revoke access/refresh JWTs, blacklist outstanding refresh tokens, and optionally delete Django sessions."""
    if not user or not getattr(user, "pk", None):
        return

    revoke_user_tokens(user.pk)

    try:
        from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

        for tok in OutstandingToken.objects.filter(user_id=user.pk):
            BlacklistedToken.objects.get_or_create(token=tok)
    except Exception:
        pass

    if clear_sessions:
        from django.contrib.sessions.models import Session
        from django.utils import timezone

        uid = str(user.pk)
        for session in Session.objects.filter(expire_date__gte=timezone.now()):
            if session.get_decoded().get("_auth_user_id") == uid:
                session.delete()


def is_user_revoked(user_id, iat: int | float) -> bool:
    """Return True if the token was issued at or before the user's latest logout revocation timestamp."""
    if not user_id or not iat:
        return False
    revoked_at = cache.get(f"jwt_revoked:user:{user_id}")
    if revoked_at is None:
        return False
    return float(iat) <= float(revoked_at)


def check_token_and_preload_user_ver(jti: str | None, user_id, iat: int | float | None) -> tuple[bool, int | None]:
    """Check both JTI and user revocation and preload user auth/tenancy version keys in ONE cache.get_many RTT."""
    from apps.rbac import cache as rbac_cache

    jti_key = f"jwt_revoked:jti:{jti}" if jti else None
    user_rev_key = f"jwt_revoked:user:{user_id}" if (user_id and iat) else None
    auth_uv_key = _auth_user_ver_key(user_id) if user_id else None
    tenancy_uv_key = rbac_cache._user_tenancy_ver_key(user_id) if user_id else None

    keys = [k for k in (jti_key, user_rev_key, auth_uv_key, tenancy_uv_key) if k]
    if not keys:
        return False, None
    try:
        found = cache.get_many(keys)
    except Exception:
        return False, None

    if jti_key and bool(found.get(jti_key)):
        return True, None
    if user_rev_key:
        revoked_at = found.get(user_rev_key)
        if revoked_at is not None and float(iat) <= float(revoked_at):
            return True, None

    req_vers = rbac_cache.get_request_bucket("vers")
    if tenancy_uv_key and found.get(tenancy_uv_key) is not None and req_vers is not None:
        req_vers[tenancy_uv_key] = int(found[tenancy_uv_key])

    auth_ver = int(found[auth_uv_key]) if (auth_uv_key and found.get(auth_uv_key) is not None) else None
    if auth_ver is not None and auth_uv_key and req_vers is not None:
        req_vers[auth_uv_key] = auth_ver
    return False, auth_ver


def get_cached_jwt_user(user_id, loader, *, preloaded_ver: int | None = None):
    """Short-TTL (30s) version-validated cache for active JWT users (skips User SQL SELECT)."""
    from apps.rbac import cache as rbac_cache

    req_users = rbac_cache.get_request_bucket("jwt_users")
    uid_str = str(user_id)
    if req_users is not None and uid_str in req_users:
        return req_users[uid_str]

    ver = preloaded_ver if preloaded_ver is not None else rbac_cache._get_version(_auth_user_ver_key(user_id))
    user_obj = None
    try:
        user_obj = cache.get(_auth_user_obj_key(user_id, ver))
    except Exception:
        user_obj = None

    if user_obj is not None and getattr(user_obj, "is_active", False):
        if req_users is not None:
            req_users[uid_str] = user_obj
        return user_obj

    user_obj = loader()
    if getattr(user_obj, "is_active", False) and rbac_cache.can_populate_shared_cache():
        try:
            cache.set(_auth_user_obj_key(user_id, ver), user_obj, timeout=rbac_cache.CACHE_TTL)
        except Exception:
            pass
    if req_users is not None:
        req_users[uid_str] = user_obj
    return user_obj
