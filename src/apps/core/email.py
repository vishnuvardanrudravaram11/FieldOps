"""Brevo Transactional Email HTTP API backend (port 443).

Used on platforms (e.g. Render Free) where outbound SMTP ports are blocked.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from email.utils import parseaddr

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger(__name__)


def _format_address(addr: str) -> dict[str, str]:
    name, email = parseaddr(addr or "")
    entry = {"email": email or addr}
    if name:
        entry["name"] = name
    return entry


class BrevoAPIEmailBackend(BaseEmailBackend):
    """Django EmailBackend that delivers messages over Brevo's HTTPS v3 API."""

    def _get_api_key(self) -> str:
        return (getattr(settings, "BREVO_API_KEY", "") or os.environ.get("BREVO_API_KEY", "")).strip()

    def _get_api_url(self) -> str:
        return (
            getattr(settings, "BREVO_API_URL", "")
            or os.environ.get("BREVO_API_URL", "")
            or "https://api.brevo.com/v3/smtp/email"
        ).strip()

    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        api_key = self._get_api_key()
        if not api_key:
            if self.fail_silently:
                logger.warning("BREVO_API_KEY is not configured; skipping %s email(s)", len(email_messages))
                return 0
            raise ImproperlyConfigured("BREVO_API_KEY must be configured to use BrevoAPIEmailBackend.")

        api_url = self._get_api_url()
        timeout = int(getattr(settings, "EMAIL_TIMEOUT", 20))
        sent = 0
        for msg in email_messages:
            if not msg.to and not msg.cc and not msg.bcc:
                continue
            payload: dict = {
                "sender": _format_address(msg.from_email or settings.DEFAULT_FROM_EMAIL),
                "to": [_format_address(addr) for addr in msg.to],
                "subject": msg.subject or "",
                "textContent": msg.body or "",
            }
            if msg.cc:
                payload["cc"] = [_format_address(addr) for addr in msg.cc]
            if msg.bcc:
                payload["bcc"] = [_format_address(addr) for addr in msg.bcc]
            if msg.reply_to:
                payload["replyTo"] = _format_address(msg.reply_to[0])
            for alt_content, mimetype in getattr(msg, "alternatives", []):
                if mimetype == "text/html" and alt_content:
                    payload["htmlContent"] = alt_content
                    break

            req = urllib.request.Request(
                api_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "accept": "application/json",
                    "api-key": api_key,
                    "content-type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if 200 <= resp.status < 300:
                        sent += 1
                    elif not self.fail_silently:
                        raise OSError(f"Brevo API returned unexpected status {resp.status}")
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                logger.error("Brevo API HTTP %s: %s", exc.code, detail)
                if not self.fail_silently:
                    raise OSError(f"Brevo API HTTP {exc.code}: {detail}") from exc
            except (urllib.error.URLError, OSError) as exc:
                logger.error("Brevo API request failed: %s", exc)
                if not self.fail_silently:
                    raise OSError(f"Brevo API request failed: {exc}") from exc
        return sent
