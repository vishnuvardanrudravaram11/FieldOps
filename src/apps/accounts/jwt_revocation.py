import time

from django.core.cache import cache

# Default fallback matching 15 minutes when SIMPLE_JWT["ACCESS_TOKEN_LIFETIME"] is unset
JWT_REVOCATION_TIMEOUT = 900


def get_jwt_revocation_timeout() -> int:
    """Return configured access token lifetime in seconds for revocation TTL."""
    from django.conf import settings

    simple_jwt = getattr(settings, "SIMPLE_JWT", {}) or {}
    lifetime = simple_jwt.get("ACCESS_TOKEN_LIFETIME")
    if lifetime is not None and hasattr(lifetime, "total_seconds"):
        return max(1, int(lifetime.total_seconds()))
    if isinstance(lifetime, (int, float)) and lifetime > 0:
        return int(lifetime)
    return JWT_REVOCATION_TIMEOUT


def revoke_token_jti(jti: str, timeout: int | None = None) -> None:
    """Blacklist an individual access token's JTI in cache for its remaining lifetime."""
    if jti:
        effective_timeout = get_jwt_revocation_timeout() if timeout is None else timeout
        cache.set(f"jwt_revoked:jti:{jti}", True, timeout=effective_timeout)


def is_jti_revoked(jti: str) -> bool:
    """Return True if the specific access token JTI has been blacklisted."""
    if not jti:
        return False
    return bool(cache.get(f"jwt_revoked:jti:{jti}"))


def revoke_user_tokens(user_id, timeout: int | None = None) -> None:
    """Record revocation timestamp for a user so all previously issued access tokens are invalid."""
    if user_id:
        effective_timeout = get_jwt_revocation_timeout() if timeout is None else timeout
        cache.set(f"jwt_revoked:user:{user_id}", time.time(), timeout=effective_timeout)


def is_user_revoked(user_id, iat: int | float) -> bool:
    """Return True if the token was issued at or before the user's latest logout revocation timestamp."""
    if not user_id or not iat:
        return False
    revoked_at = cache.get(f"jwt_revoked:user:{user_id}")
    if revoked_at is None:
        return False
    return float(iat) <= float(revoked_at)
