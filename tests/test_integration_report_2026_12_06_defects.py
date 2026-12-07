"""Regression suite for 2026-12-06 Integration Testing Report defects (DEF-001 and DEF-002)."""

import pytest
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.incidents import services as incident_services

NIL_UUID = "00000000-0000-0000-0000-000000000000"


def _bearer_csrf_client(user, org=None) -> APIClient:
    """Return an APIClient with enforce_csrf_checks=True authenticated solely via Bearer JWT."""
    client = APIClient(enforce_csrf_checks=True)
    access = str(RefreshToken.for_user(user).access_token)
    creds = {"HTTP_AUTHORIZATION": f"Bearer {access}"}
    if org is not None:
        creds["HTTP_X_ORGANIZATION"] = str(org.pk)
    client.credentials(**creds)
    return client


@pytest.mark.django_db
def test_def001_malformed_non_uuid_routes_return_json_404_not_html_csrf_403(
    platform_admin, org_a, site_a1, owner_a, tech_a, make_asset, make_member
):
    """DEF-001 (27 cases): Unmatched non-UUID /api/v1/ unsafe routes return JSON 404 under CSRF middleware."""
    admin_client = _bearer_csrf_client(platform_admin)
    owner_client = _bearer_csrf_client(owner_a, org_a)
    tech_client = _bearer_csrf_client(tech_a, org_a)

    asset = make_asset(org_a, site_a1, "AST-INT-DEF001")
    reporter_m = make_member(org_a, "reporter.int.def1@test.example", "technician")
    sr = incident_services.create_request(
        org_a, asset=asset, reporter=reporter_m, actor=reporter_m.user, title="Comment Malformed ID Test"
    )

    cases = [
        # Platform organization routes (6 cases)
        (admin_client, "delete", "/api/v1/platform/organizations/not-a-uuid/"),
        (admin_client, "patch", "/api/v1/platform/organizations/not-a-uuid/"),
        (admin_client, "post", "/api/v1/platform/organizations/not-a-uuid/"),
        (admin_client, "patch", "/api/v1/platform/organizations/not-a-uuid/status/"),
        (admin_client, "post", "/api/v1/platform/organizations/not-a-uuid/status/"),
        (admin_client, "post", "/api/v1/platform/organizations/not-a-uuid/users/"),
        # Incident / request / service-request comment delete routes (3 cases + valid parent w/ non-UUID comment)
        (owner_client, "delete", "/api/v1/incidents/not-a-uuid/comments/not-a-uuid/"),
        (owner_client, "delete", "/api/v1/requests/not-a-uuid/comments/not-a-uuid/"),
        (owner_client, "delete", "/api/v1/service-requests/not-a-uuid/comments/not-a-uuid/"),
        (owner_client, "delete", f"/api/v1/requests/{sr.pk}/comments/not-a-uuid/"),
        # Workspace job execution routes (14 cases)
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/complete/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/defects/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/evidence/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/labor/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/materials/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/meters/reading/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/notes/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/parts/consume/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/parts/return/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/pause/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/resume/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/start/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/travel/"),
        (tech_client, "post", "/api/v1/workspace/jobs/not-a-uuid/verify-asset/"),
        # Workspace shift & technician routes (4 cases)
        (owner_client, "delete", "/api/v1/workspace/shifts/not-a-uuid/"),
        (owner_client, "patch", "/api/v1/workspace/shifts/not-a-uuid/"),
        (owner_client, "patch", "/api/v1/workspace/technicians/not-a-uuid/"),
        (owner_client, "post", "/api/v1/workspace/technicians/not-a-uuid/availability/"),
    ]

    for client, method, url in cases:
        resp = getattr(client, method)(url, data={}, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND, f"{method.upper()} {url} returned {resp.status_code}: {resp.content!r}"
        assert "application/json" in resp.get("Content-Type", "")
        payload = resp.json()
        assert payload["error"]["code"] == "not_found"
        assert payload["error"]["request_id"]
        assert "csrf" not in resp.content.decode("utf-8").lower()


@pytest.mark.django_db
def test_def002_readonly_auditor_denied_403_before_lookup_or_validation(
    org_a, make_member, as_user
):
    """DEF-002 (10 cases): Read-only auditor receives 403 before 404 lookup or 400 serializer validation."""
    auditor = make_member(org_a, "auditor.int.def2@test.example", "auditor")
    auditor_client = as_user(auditor.user, org_a)

    denied_endpoints = [
        f"/api/v1/inspections/{NIL_UUID}/complete/",
        f"/api/v1/inspections/{NIL_UUID}/evidence/",
        f"/api/v1/inspections/{NIL_UUID}/findings/",
        f"/api/v1/inspections/{NIL_UUID}/responses/",
        f"/api/v1/workspace/jobs/{NIL_UUID}/defects/",
        f"/api/v1/workspace/jobs/{NIL_UUID}/verify-asset/",
        "/api/v1/work-order-parts/",
        f"/api/v1/incidents/{NIL_UUID}/transition/",
        f"/api/v1/requests/{NIL_UUID}/transition/",
        f"/api/v1/service-requests/{NIL_UUID}/transition/",
    ]

    for url in denied_endpoints:
        resp = auditor_client.post(url, data={}, format="json")
        assert resp.status_code == status.HTTP_403_FORBIDDEN, (
            f"POST {url} as auditor returned {resp.status_code}: {resp.content!r}"
        )

    # Stores manager also lacks inventory.request -> denied 403 before 400 validation.
    stores = make_member(org_a, "stores.int.def2@test.example", "stores_manager")
    stores_client = as_user(stores.user, org_a)
    assert stores_client.post("/api/v1/work-order-parts/", data={}, format="json").status_code == status.HTTP_403_FORBIDDEN

    # Permitted callers still pass HasOrgPermission and reach normal lookup/validation.
    tech = make_member(org_a, "tech.int.def2@test.example", "technician")
    tech_client = as_user(tech.user, org_a)
    assert tech_client.post(f"/api/v1/inspections/{NIL_UUID}/complete/", data={}, format="json").status_code == status.HTTP_404_NOT_FOUND
    assert tech_client.post(f"/api/v1/workspace/jobs/{NIL_UUID}/verify-asset/", data={}, format="json").status_code == status.HTTP_404_NOT_FOUND
    assert tech_client.post(f"/api/v1/workspace/jobs/{NIL_UUID}/defects/", data={}, format="json").status_code == status.HTTP_404_NOT_FOUND
    assert tech_client.post("/api/v1/work-order-parts/", data={}, format="json").status_code == status.HTTP_400_BAD_REQUEST

    ops = make_member(org_a, "ops.int.def2@test.example", "operations_manager")
    ops_client = as_user(ops.user, org_a)
    assert ops_client.post(f"/api/v1/service-requests/{NIL_UUID}/transition/", data={}, format="json").status_code == status.HTTP_404_NOT_FOUND

    client_req = make_member(org_a, "client.int.def2@test.example", "client_requester")
    client_req_api = as_user(client_req.user, org_a)
    assert client_req_api.post(f"/api/v1/service-requests/{NIL_UUID}/transition/", data={}, format="json").status_code == status.HTTP_404_NOT_FOUND
