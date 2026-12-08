from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import caches
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.api import _FALLBACK_THROTTLE_CACHE
from apps.accounts.jwt_revocation import get_jwt_revocation_timeout, revoke_token_jti
from apps.files import services as file_services
from apps.incidents import services as incident_services
from apps.rbac.models import Role

pytestmark = pytest.mark.django_db

PASSWORD = "Correct-Horse-Battery-9"
PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc`\x00\x02\x00\x00\x05\x00\x01\x1e\x9c\xe1\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _clear_throttle_caches():
    _FALLBACK_THROTTLE_CACHE.clear()
    for alias in ("login_throttle", "default"):
        try:
            caches[alias].clear()
        except Exception:
            pass


def test_refresh_burst_does_not_throttle_login_from_same_ip(org_a, owner_a, tech_a):
    """BUG-001: Refresh bursts from a shared NAT/IP must never exhaust the /auth/token/ login bucket."""
    _clear_throttle_caches()
    shared_ip = "198.51.100.77"
    client = APIClient()

    try:
        # Obtain a valid refresh token for owner_a first (consumes 1 login token on shared_ip).
        login_a = client.post(
            "/api/v1/auth/token/",
            {"email": owner_a.email, "password": PASSWORD},
            format="json",
            REMOTE_ADDR=shared_ip,
        )
        assert login_a.status_code == 200
        refresh_token = login_a.json()["refresh"]

        # Exhaust a tight refresh limit from the same IP; refresh should hit 429 on its own scope.
        with override_settings(
            REST_FRAMEWORK={
                "DEFAULT_THROTTLE_RATES": {
                    "anon": "10000/min",
                    "user": "10000/min",
                    "login": "10/min",
                    "refresh": "3/min",
                    "token_resolve": "10000/min",
                }
            }
        ):
            statuses = []
            for _ in range(5):
                r_ref = client.post(
                    "/api/v1/auth/token/refresh/",
                    {"refresh": refresh_token},
                    format="json",
                    REMOTE_ADDR=shared_ip,
                )
                statuses.append(r_ref.status_code)
                if r_ref.status_code == 200 and "refresh" in r_ref.json():
                    refresh_token = r_ref.json()["refresh"]
            assert 429 in statuses

            # Another user logging in from the exact same IP still has clean login quota.
            login_b = client.post(
                "/api/v1/auth/token/",
                {"email": tech_a.email, "password": PASSWORD},
                format="json",
                REMOTE_ADDR=shared_ip,
            )
            assert login_b.status_code == 200
    finally:
        _clear_throttle_caches()


def test_revoked_jwt_rejected_on_download_and_media_and_suspended_member_not_swallowed(
    client, org_a, owner_a, make_member, tmp_path, settings
):
    """BUG-002 & IMP-011: Revoked JWTs must return 401 on file/media routes; suspended memberships raise 403."""
    settings.MEDIA_ROOT = tmp_path
    role_a = Role.objects.unscoped().filter(organization=org_a).first()
    att = file_services.attach(
        SimpleUploadedFile("secret.png", PNG, content_type="image/png"),
        target=role_a,
        organization=org_a,
        user=owner_a,
    )

    api = APIClient()
    login_resp = api.post(
        "/api/v1/auth/token/",
        {"email": owner_a.email, "password": PASSWORD},
        format="json",
        REMOTE_ADDR="198.51.100.88",
    )
    assert login_resp.status_code == 200
    access_token = login_resp.json()["access"]
    refresh_token = login_resp.json()["refresh"]

    download_url = reverse("files:download", args=[att.pk])
    media_url = f"/media/{att.file.name}"

    # Before logout: both file download and media route work with Bearer JWT.
    dl_ok = client.get(download_url, HTTP_AUTHORIZATION=f"Bearer {access_token}")
    assert dl_ok.status_code == 200
    assert "secret.png" in dl_ok.headers["Content-Disposition"]

    media_ok = client.get(media_url, HTTP_AUTHORIZATION=f"Bearer {access_token}")
    assert media_ok.status_code == 200

    # Logout blacklists refresh + access token JTI.
    logout_resp = api.post(
        "/api/v1/auth/logout/",
        {"refresh": refresh_token},
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {access_token}",
    )
    assert logout_resp.status_code == 200

    # After logout: revoked access token is rejected cleanly with 401 on both endpoints.
    dl_revoked = client.get(download_url, HTTP_AUTHORIZATION=f"Bearer {access_token}")
    assert dl_revoked.status_code == 401
    media_revoked = client.get(media_url, HTTP_AUTHORIZATION=f"Bearer {access_token}")
    assert media_revoked.status_code == 401

    # IMP-011: Suspended member with an otherwise valid Bearer JWT receives 403 (not masked by bare except).
    suspended_m = make_member(org_a, "suspended@alpha.test", "technician", active=False)
    suspended_token = str(RefreshToken.for_user(suspended_m.user).access_token)
    assert client.get(download_url, HTTP_AUTHORIZATION=f"Bearer {suspended_token}").status_code == 403
    assert client.get(media_url, HTTP_AUTHORIZATION=f"Bearer {suspended_token}").status_code == 403


def test_media_route_enforces_per_attachment_scope_and_rbac(
    client, org_a, owner_a, tech_a, site_a1, site_a2, make_asset, make_member, make_scoped_member, platform_admin, tmp_path, settings
):
    """BUG-003: /media/<path> must enforce the same object-scope & RBAC checks as /app/files/<id>/download/."""
    settings.MEDIA_ROOT = tmp_path

    # 1. Object-scoped incident attachment on site_a2.
    asset_a2 = make_asset(org_a, site_a2, "PUMP-S2")
    reporter_m = make_member(org_a, "reporter_s2@alpha.test", "technician")
    sr = incident_services.create_request(
        org_a,
        asset=asset_a2,
        reporter=reporter_m,
        actor=reporter_m.user,
        title="Site 2 leak",
    )
    att_s2 = file_services.attach(
        SimpleUploadedFile("evidence_s2.png", PNG, content_type="image/png"),
        target=sr,
        organization=org_a,
        user=owner_a,
        read_permission="incident.view",
    )

    scoped_tech_s1 = make_scoped_member(org_a, "scoped_s1@alpha.test", "technician", [site_a1]).user
    scoped_token = str(RefreshToken.for_user(scoped_tech_s1).access_token)
    owner_token = str(RefreshToken.for_user(owner_a).access_token)

    media_s2 = f"/media/{att_s2.file.name}"
    dl_s2 = reverse("files:download", args=[att_s2.pk])

    # Out-of-scope technician in same org receives 404 on BOTH download and /media/ (session & JWT).
    client.force_login(scoped_tech_s1)
    assert client.get(dl_s2).status_code == 404
    assert client.get(media_s2).status_code == 404
    client.logout()
    assert client.get(media_s2, HTTP_AUTHORIZATION=f"Bearer {scoped_token}").status_code == 404

    # Portal requester in same org cannot read another user's internal attachment on the incident.
    client_req = make_member(org_a, "requester@alpha.test", "client_requester")
    req_sr = incident_services.create_request(
        org_a,
        asset=asset_a2,
        reporter=client_req,
        actor=client_req.user,
        title="Portal requester incident",
    )
    att_internal = file_services.attach(
        SimpleUploadedFile("internal_only.png", PNG, content_type="image/png"),
        target=req_sr,
        organization=org_a,
        user=owner_a,
        read_permission="incident.view",
    )
    client.force_login(client_req.user)
    assert client.get(reverse("files:download", args=[att_internal.pk])).status_code == 404
    assert client.get(f"/media/{att_internal.file.name}").status_code == 404
    client.logout()

    # 2. Fallback read_permission RBAC when model has no custom checker (e.g. Role attachment).
    role_a = Role.objects.unscoped().filter(organization=org_a).first()
    att_role = file_services.attach(
        SimpleUploadedFile("role_policy.png", PNG, content_type="image/png"),
        target=role_a,
        organization=org_a,
        user=owner_a,
        read_permission="role.manage",
    )
    client.force_login(tech_a)
    assert client.get(reverse("files:download", args=[att_role.pk])).status_code == 403
    assert client.get(f"/media/{att_role.file.name}").status_code == 403
    client.logout()

    # Authorized org owner and platform admin succeed with 200 on both routes.
    r_owner = client.get(media_s2, HTTP_AUTHORIZATION=f"Bearer {owner_token}")
    assert r_owner.status_code == 200

    client.force_login(platform_admin)
    r_admin = client.get(media_s2)
    assert r_admin.status_code == 200
    assert b"".join(r_admin.streaming_content) == PNG


def test_jwt_revocation_timeout_tracks_configured_access_lifetime():
    """IMP-002: Default JWT revocation timeout must follow SIMPLE_JWT['ACCESS_TOKEN_LIFETIME']."""
    with override_settings(SIMPLE_JWT={"ACCESS_TOKEN_LIFETIME": timedelta(minutes=30)}):
        assert get_jwt_revocation_timeout() == 1800
        with patch("apps.accounts.jwt_revocation.cache.set") as mock_set:
            revoke_token_jti("sample-jti")
        mock_set.assert_called_once_with("jwt_revoked:jti:sample-jti", True, timeout=1800)


def test_site_api_rejects_script_and_html_in_name(org_a, owner_a, as_user):
    """IMP-009 / API-SITE-09: Reject HTML tags and script injection payloads in Site API names."""
    c = as_user(owner_a, org_a)

    bad_create = c.post(
        "/api/v1/sites/",
        {"code": "XSS-01", "name": "<script>alert(1)</script>"},
        format="json",
    )
    assert bad_create.status_code == 400
    create_fields = bad_create.json()["error"]["details"]["fields"]
    assert "name" in create_fields

    good_create = c.post(
        "/api/v1/sites/",
        {"code": "SITE-OK-1", "name": "Alpha Site 1 & Depot"},
        format="json",
    )
    assert good_create.status_code == 201
    site_id = good_create.json()["id"]

    bad_patch = c.patch(
        f"/api/v1/sites/{site_id}/",
        {"name": "<img src=x onerror=alert(1)>"},
        format="json",
    )
    assert bad_patch.status_code == 400
    assert "name" in bad_patch.json()["error"]["details"]["fields"]
