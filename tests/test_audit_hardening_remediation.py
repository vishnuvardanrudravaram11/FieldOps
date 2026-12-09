from unittest.mock import MagicMock, patch

import pytest
from django.core import mail
from django.core.cache import caches
from django.test import override_settings
from django.urls import reverse
from rest_framework import status

from apps.accounts.jwt_revocation import is_user_revoked
from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.incidents import services as inc_services
from apps.portal import selectors as portal_selectors
from apps.portal.models import PortalAccount


@pytest.mark.django_db
def test_f01_portal_client_cannot_read_staff_created_request(make_org, make_member, make_site, make_asset, as_user, client):
    """F-01: Portal client must get None/404 for staff-created ServiceRequests (UUID and number)."""
    org = make_org("F01 Org", "owner@f01.test")
    site = make_site(org, "S-F01", "Site F01")
    asset = make_asset(org, site, "A-F01")
    staff = make_member(org, "staff@f01.test", "supervisor")

    portal_member = make_member(org, "client@f01.test", "client_requester")
    portal_user = portal_member.user
    PortalAccount.objects.create(organization=org, membership=portal_member, company_name="Client Co", is_enabled=True)

    staff_sr = inc_services.create_request(
        org,
        asset=asset,
        title="Staff internal request",
        severity="HIGH",
        service_impact="NONE",
        reporter=staff,
        actor=staff.user,
    )
    own_sr = inc_services.create_request(
        org,
        asset=asset,
        title="Client own request",
        severity="LOW",
        service_impact="NONE",
        reporter=portal_member,
        actor=portal_user,
    )

    assert portal_selectors.get_client_request(portal_member, own_sr.pk) is not None
    assert portal_selectors.get_client_request(portal_member, staff_sr.pk) is None
    assert portal_selectors.get_client_request(portal_member, staff_sr.number) is None

    api_client = as_user(portal_user, org)
    assert api_client.get(f"/api/v1/portal/requests/{own_sr.pk}/").status_code == status.HTTP_200_OK
    assert api_client.get(f"/api/v1/portal/requests/{staff_sr.pk}/").status_code == status.HTTP_404_NOT_FOUND
    assert api_client.get(f"/api/v1/portal/requests/{staff_sr.number}/").status_code == status.HTTP_404_NOT_FOUND

    client.force_login(portal_user)
    assert client.get(f"/app/portal/requests/{staff_sr.pk}/").status_code == 404


@pytest.mark.django_db
def test_f04_f07_health_endpoints_auth_and_worker_truthfulness(client, make_org, make_member):
    """F-04 & F-07: Infra health probes require platform admin, never fake worker health, and gate simulate_degraded."""
    org = make_org("F04 Org", "owner@f04.test")
    regular = make_member(org, "user@f04.test", "supervisor")
    platform_admin = User.objects.create_user(
        email="padmin@f04.test", password="Password123!", is_platform_admin=True
    )

    for url in ("/health/db/", "/health/email/", "/health/workers/"):
        assert client.get(url).status_code == 401
        client.force_login(regular.user)
        assert client.get(url).status_code == 403
        client.logout()

    client.force_login(platform_admin)
    assert client.get("/health/db/").status_code == 200
    assert client.get("/health/email/").status_code == 200

    # memory:// broker must return 503 degraded, not 200
    with override_settings(CELERY_BROKER_URL="memory://"):
        res = client.get("/health/workers/")
        assert res.status_code == 503
        assert res.json()["status"] == "degraded"
        assert res.json()["workers"] == []

    # Real broker with 0 responding workers must return 503, not synthetic worker name
    mock_conn = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    with override_settings(CELERY_BROKER_URL="redis://127.0.0.1:6379/0"), \
         patch("config.celery.app.connection", return_value=mock_conn), \
         patch("config.celery.app.control.ping", return_value=[]):
        res = client.get("/health/workers/")
        assert res.status_code == 503
        assert res.json()["workers"] == []

    # Real broker + responding worker returns 200
    with override_settings(CELERY_BROKER_URL="redis://127.0.0.1:6379/0"), \
         patch("config.celery.app.connection", return_value=mock_conn), \
         patch("config.celery.app.control.ping", return_value=[{"celery@node1": {"ok": "pong"}}]):
        res = client.get("/health/workers/")
        assert res.status_code == 200
        assert res.json()["workers"] == ["celery@node1"]

    # simulate_degraded is ignored outside DEBUG/TESTING
    with override_settings(DEBUG=False, TESTING=False):
        assert client.get("/health/ready/?simulate_degraded=1").status_code == 200
        assert client.get("/api/v1/health/ready/?simulate_degraded=1").status_code == 200


@pytest.mark.django_db
def test_f08_public_registration_honeypot_throttle_and_pii_minimization(client):
    """F-08: client_register rejects honeypot, throttles at 5/15m, and minimizes PII in AuditLog."""
    from django.conf import settings

    caches["login_throttle" if "login_throttle" in settings.CACHES else "default"].clear()
    url = reverse("ui:client_register")
    payload = {
        "full_name": "Jane Doe",
        "email": "jane@example.com",
        "phone": "+15550123456",
        "company_name": "Acme Facilities",
        "facility_address": "123 Main St",
        "service_scope": "HVAC maintenance",
        "terms_accepted": "on",
    }

    # Honeypot filled -> 400 and no AuditLog
    bot_res = client.post(url, {**payload, "website": "https://spam.invalid"})
    assert bot_res.status_code == 400
    assert AuditLog.objects.filter(action="portal.client_onboarding_requested").count() == 0

    # 5 valid submissions succeed, 6th is 429
    for _ in range(5):
        res = client.post(url, payload)
        assert res.status_code == 200

    throttled = client.post(url, payload)
    assert throttled.status_code == 429

    log = AuditLog.objects.filter(action="portal.client_onboarding_requested").latest("created_at")
    assert "jane@example.com" not in log.target_repr
    assert "phone" not in log.metadata
    assert "address" not in log.metadata
    assert log.metadata["email_domain"] == "example.com"
    assert log.metadata["has_phone"] is True


@pytest.mark.django_db
def test_f09_platform_admin_owner_password_reset_validates_revokes_and_notifies(client, make_org):
    """F-09: owner password reset enforces Django password validators, revokes JWTs/sessions, and emails owner."""
    org = make_org("F09 Org", "owner@f09.test")
    owner = User.objects.get(email="owner@f09.test")
    platform_admin = User.objects.create_user(
        email="padmin@f09.test", password="Password123!", is_platform_admin=True
    )

    # Log owner in first to create an active Django session
    client.force_login(owner)
    owner_session_key = client.session.session_key
    client.logout()

    client.force_login(platform_admin)
    url = reverse("platform_admin:organization_owner_credentials", kwargs={"org_id": org.pk})

    # Common/weak password rejected by validate_password
    weak_res = client.post(url, {"new_password": "password123"})
    assert weak_res.status_code == 302
    owner.refresh_from_db()
    assert not owner.check_password("password123")

    # Strong password accepted, JWTs revoked, session deleted, email sent
    mail.outbox.clear()
    ok_res = client.post(url, {"new_password": "Str0ng!OwnerPass#2026"})
    assert ok_res.status_code == 302
    owner.refresh_from_db()
    assert owner.check_password("Str0ng!OwnerPass#2026")
    assert is_user_revoked(owner.pk, 1)
    from django.contrib.sessions.models import Session
    assert not Session.objects.filter(session_key=owner_session_key).exists()
    assert len(mail.outbox) == 1
    assert owner.email in mail.outbox[0].to


def test_f10_prod_settings_no_wildcard_onrender_trust():
    """F-10: prod.py must not trust wildcard *.onrender.com or .onrender.com."""
    from pathlib import Path

    prod_src = Path("src/config/settings/prod.py").read_text(encoding="utf-8")
    assert "https://*.onrender.com" not in prod_src
    assert '".onrender.com"' not in prod_src
