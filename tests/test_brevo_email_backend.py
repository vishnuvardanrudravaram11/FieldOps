import io
import json
import urllib.error
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMultiAlternatives, send_mail
from django.test import override_settings

from apps.accounts.models import User


def test_brevo_api_backend_sends_text_and_html():
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        resp = MagicMock()
        resp.status = 201
        resp.__enter__.return_value = resp
        return resp

    with override_settings(
        EMAIL_BACKEND="apps.core.email.BrevoAPIEmailBackend",
        BREVO_API_KEY="xkeysib-test-key",
        BREVO_API_URL="https://api.brevo.com/v3/smtp/email",
        DEFAULT_FROM_EMAIL="FieldOps Nexus <no-reply@fieldops.io>",
        EMAIL_TIMEOUT=15,
    ), patch("apps.core.email.urllib.request.urlopen", side_effect=fake_urlopen):
        msg = EmailMultiAlternatives(
            subject="Welcome",
            body="Plain text body",
            to=["User Name <user@example.org>"],
            reply_to=["support@fieldops.io"],
        )
        msg.attach_alternative("<p>HTML body</p>", "text/html")
        assert msg.send() == 1

    assert captured["url"] == "https://api.brevo.com/v3/smtp/email"
    assert captured["headers"]["api-key"] == "xkeysib-test-key"
    assert captured["timeout"] == 15
    assert captured["body"]["sender"] == {"email": "no-reply@fieldops.io", "name": "FieldOps Nexus"}
    assert captured["body"]["to"] == [{"email": "user@example.org", "name": "User Name"}]
    assert captured["body"]["replyTo"] == {"email": "support@fieldops.io"}
    assert captured["body"]["textContent"] == "Plain text body"
    assert captured["body"]["htmlContent"] == "<p>HTML body</p>"


def test_brevo_api_backend_missing_key_and_http_error():
    with override_settings(EMAIL_BACKEND="apps.core.email.BrevoAPIEmailBackend", BREVO_API_KEY=""):
        with pytest.raises(ImproperlyConfigured):
            send_mail("Subj", "Body", "from@fieldops.io", ["to@example.org"])
        assert send_mail("Subj", "Body", "from@fieldops.io", ["to@example.org"], fail_silently=True) == 0

    http_err = urllib.error.HTTPError(
        url="https://api.brevo.com/v3/smtp/email",
        code=401,
        msg="Unauthorized",
        hdrs=None,
        fp=io.BytesIO(b'{"message":"invalid key"}'),
    )
    with override_settings(EMAIL_BACKEND="apps.core.email.BrevoAPIEmailBackend", BREVO_API_KEY="bad-key"), \
         patch("apps.core.email.urllib.request.urlopen", side_effect=http_err):
        with pytest.raises(OSError, match="Brevo API HTTP 401"):
            send_mail("Subj", "Body", "from@fieldops.io", ["to@example.org"])
        assert send_mail("Subj", "Body", "from@fieldops.io", ["to@example.org"], fail_silently=True) == 0


@pytest.mark.django_db
def test_health_email_reports_brevo_api_readiness(client):
    padmin = User.objects.create_user(email="padmin@brevo-health.test", password="Password123!", is_platform_admin=True)
    client.force_login(padmin)

    with override_settings(EMAIL_BACKEND="apps.core.email.BrevoAPIEmailBackend", BREVO_API_KEY=""):
        res = client.get("/health/email/").json()
        assert res["status"] == "degraded"
        assert res["relay"] == "unconfigured"

    with override_settings(EMAIL_BACKEND="apps.core.email.BrevoAPIEmailBackend", BREVO_API_KEY="xkeysib-ok"):
        res = client.get("/health/email/").json()
        assert res["status"] == "ok"
        assert res["relay"] == "ready"
