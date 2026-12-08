"""Client network identity helpers shared by django-axes (login throttling) and the audit log.

Why this exists (incident 2026-10-03): behind Nginx every request has REMOTE_ADDR = the proxy, so per-IP
throttling treated all users as one client. ``client_ip`` honours X-Forwarded-For ONLY for the number of trusted
proxy hops configured in ``TRUSTED_PROXY_COUNT`` (0 = ignore the header entirely, so it cannot be spoofed).
"""
import ipaddress
import socket
from urllib.parse import urlparse

from django.conf import settings


def _valid(value: str) -> str | None:
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def client_ip(request) -> str | None:
    remote = _valid(request.META.get("REMOTE_ADDR", "")) if request.META.get("REMOTE_ADDR") else None
    hops = getattr(settings, "TRUSTED_PROXY_COUNT", 0)
    if hops > 0:
        # Behind Render + Cloudflare edge proxies, CF-Connecting-IP / True-Client-IP identify the real
        # external caller even when X-Forwarded-For appends rotating Cloudflare/ingress proxy hops.
        if getattr(settings, "TRUST_CLOUDFLARE_HEADERS", False):
            for header in ("HTTP_CF_CONNECTING_IP", "HTTP_TRUE_CLIENT_IP"):
                candidate = _valid(request.META.get(header, ""))
                if candidate:
                    return candidate
        # Each trusted proxy appends the address it received the request from; the client is `hops` entries
        # from the right. Anything the client itself put at the left of the header is ignored.
        chain = [p for p in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if p.strip()]
        if len(chain) >= hops:
            candidate = _valid(chain[-hops])
            if candidate:
                return candidate
    return remote


def axes_username(request, credentials=None) -> str | None:
    """Username used by django-axes for lockout bookkeeping: the credential Django passes to authenticate()
    (key ``username``, even though our USERNAME_FIELD is ``email``), normalised so that case/whitespace
    variants cannot dodge the failure counter."""
    value = None
    if credentials and isinstance(credentials, dict):
        if isinstance(credentials.get("body"), dict):
            value = credentials["body"].get("username") or credentials["body"].get("email")
        if not value:
            value = credentials.get("username") or credentials.get("email")
    if value is None and request:
        data = getattr(request, "data", None) or getattr(request, "POST", None)
        if data and hasattr(data, "get"):
            if isinstance(data.get("body"), dict):
                value = data["body"].get("username") or data["body"].get("email")
            if not value:
                value = data.get("username") or data.get("email")
        if value is None:
            # For JSON API requests (like /api/v1/auth/token/) where DRF hasn't yet parsed request.data
            try:
                body = getattr(request, "_body", None)
                if body is None and hasattr(request, "body"):
                    body = request.body
                if body:
                    import json
                    payload = json.loads(body.decode("utf-8", errors="replace"))
                    if isinstance(payload, dict):
                        if isinstance(payload.get("body"), dict):
                            value = payload["body"].get("username") or payload["body"].get("email")
                        if not value:
                            value = payload.get("username") or payload.get("email")
            except Exception:
                pass
    return value.strip().lower()[:254] if isinstance(value, str) and value.strip() else None


_SUPPRESSED_EMAIL_SUFFIXES = (
    "@example.com",
    ".example",
    ".example.com",
    ".test",
    ".invalid",
    ".local",
)


def is_suppressed_test_email(email: str) -> bool:
    """Return True when ``email`` belongs to a reserved/test domain and should not trigger real SMTP."""
    from django.conf import settings

    email_backend = getattr(settings, "EMAIL_BACKEND", "").lower()
    if "locmem" in email_backend:
        return False
    cleaned = (email or "").strip().lower()
    return bool(cleaned) and any(cleaned.endswith(suffix) for suffix in _SUPPRESSED_EMAIL_SUFFIXES)


_METADATA_HOSTS = frozenset({
    "localhost",
    "metadata.google.internal",
    "metadata",
    "instance-data",
    "169.254.169.254",
    "127.0.0.1",
    "::1",
    "0",
    "localtest.me",
    "lvh.me",
    "vcap.me",
})

_BLOCKED_HOST_SUFFIXES = (
    ".internal",
    ".local",
    ".localdomain",
    ".localhost",
    ".nip.io",
    ".sslip.io",
    ".xip.io",
    ".localtest.me",
    ".lvh.me",
    ".vcap.me",
)


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        return True
    ipv4_mapped = getattr(ip, "ipv4_mapped", None)
    if ipv4_mapped is not None:
        return _is_blocked_ip(ipv4_mapped)
    return False


def validate_webhook_url(value: str) -> str:
    """Validate that a webhook target URL is public HTTP(S) and does not resolve to internal/metadata IPs."""
    parsed = urlparse(value or "")
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Target URL must use http:// or https:// with a valid host.")
    host = (parsed.hostname or "").lower().strip().rstrip(".")
    if not host:
        raise ValueError("Target URL cannot point to loopback, private, or cloud metadata addresses.")

    blocked_msg = "Target URL cannot point to loopback, private, or cloud metadata addresses."
    if host in _METADATA_HOSTS or any(host.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES):
        raise ValueError(blocked_msg)

    if host.isdigit():
        try:
            ip = ipaddress.IPv4Address(int(host))
        except (ValueError, ipaddress.AddressValueError) as exc:
            raise ValueError(blocked_msg) from exc
        if _is_blocked_ip(ip):
            raise ValueError(blocked_msg)

    try:
        raw_ip = socket.inet_aton(host)
    except OSError:
        raw_ip = None
    if raw_ip is not None:
        ip_str = socket.inet_ntoa(raw_ip)
        try:
            if _is_blocked_ip(ipaddress.ip_address(ip_str)):
                raise ValueError(blocked_msg)
        except ValueError as exc:
            if str(exc) == blocked_msg:
                raise

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and _is_blocked_ip(ip):
        raise ValueError(blocked_msg)

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        infos = []
    for _family, _, _, _, sockaddr in infos:
        ip_str = sockaddr[0].split("%", 1)[0]
        try:
            if _is_blocked_ip(ipaddress.ip_address(ip_str)):
                raise ValueError(blocked_msg)
        except ValueError as exc:
            if str(exc) == blocked_msg:
                raise

    return value
