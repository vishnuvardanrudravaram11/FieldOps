"""Regression tests for DEF-001 through DEF-009 from the 2026-12-06 functional test report."""

import datetime
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from axes.handlers.proxy import AxesProxyHandler
from axes.models import AccessAttempt
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.checklists import services as checklist_services
from apps.checklists.models import ChecklistItem
from apps.contracts import services as contract_services
from apps.core.api_views import clear_cached_schema
from apps.portal.models import PortalAccount, PortalAssetGrant
from apps.rbac.models import Role
from apps.sites.models import Shift
from apps.tenancy.models import Membership
from apps.workorders import services as wo_services
from apps.workorders.models import WorkOrder
from tests.conftest import PASSWORD


def _owner_membership(org):
    return (
        Membership.objects.unscoped()
        .filter(
            organization=org,
            membership_roles__role__system_key="owner",
        )
        .order_by("created_at")
        .first()
    )


def _create_in_progress_work_order(p3):
    owner_member = _owner_membership(p3["org"])
    wo = wo_services.create_work_order(
        p3["org"],
        site_id=p3["site"].pk,
        asset=p3["asset"],
        actor=owner_member.user,
        membership=owner_member,
        title="Inspect main pump bearing assembly",
        work_type=WorkOrder.WorkType.PREVENTIVE,
        priority=WorkOrder.Priority.HIGH,
    )
    t_start = timezone.now() + timedelta(hours=1)
    wo = wo_services.plan_work_order(
        wo,
        membership=p3["planner"],
        actor=p3["planner"].user,
        work_type=WorkOrder.WorkType.PREVENTIVE,
        priority=WorkOrder.Priority.HIGH,
        planned_start=t_start,
        planned_end=t_start + timedelta(hours=3),
        estimated_hours=Decimal("2.00"),
        due_at=t_start + timedelta(days=2),
    )
    wo = wo_services.assign_work_order(
        wo,
        membership=p3["planner"],
        actor=p3["planner"].user,
        assignee_id=p3["tech"].pk,
        scheduled_start=t_start,
        scheduled_end=t_start + timedelta(hours=3),
    )
    wo = wo_services.dispatch_work_order(wo, membership=p3["planner"], actor=p3["planner"].user)
    return wo_services.start_work_order(wo, membership=p3["tech"], actor=p3["tech"].user)


@pytest.mark.django_db
def test_def_001_client_requester_invite_uses_bulk_asset_grants(make_org, make_site, make_asset, as_user):
    """DEF-001: Inviting or updating a client_requester grants active assets in O(1) bulk queries."""
    org_small = make_org("Bulk Small Org", "owner-small@def001.test")
    site_small = make_site(org_small, "S-SMALL", "Small Site")
    for idx in range(5):
        make_asset(org_small, site_small, f"AST-SM-{idx:03d}")
    owner_small = _owner_membership(org_small)
    role_small = Role.objects.unscoped().get(organization=org_small, system_key="client_requester")
    client_small = as_user(owner_small.user, org_small)

    with CaptureQueriesContext(connection) as ctx_small:
        resp_small = client_small.post(
            "/api/v1/members/",
            {
                "email": "client-small@def001.test",
                "full_name": "Client Small",
                "role_ids": [str(role_small.pk)],
            },
            format="json",
        )
    assert resp_small.status_code == 201
    assert resp_small.data["status"] == "INVITED"

    org_large = make_org("Bulk Large Org", "owner-large@def001.test")
    site_large = make_site(org_large, "S-LARGE", "Large Site")
    for idx in range(30):
        make_asset(org_large, site_large, f"AST-LG-{idx:03d}")
    owner_large = _owner_membership(org_large)
    role_large = Role.objects.unscoped().get(organization=org_large, system_key="client_requester")
    client_large = as_user(owner_large.user, org_large)

    with CaptureQueriesContext(connection) as ctx_large:
        resp_large = client_large.post(
            "/api/v1/users/",
            {
                "email": "client-large@def001.test",
                "full_name": "Client Large",
                "role_ids": [str(role_large.pk)],
            },
            format="json",
        )
    assert resp_large.status_code == 201
    assert resp_large.data["status"] == "INVITED"

    member_id = resp_large.data["id"]
    portal_acct = PortalAccount.objects.unscoped().get(organization=org_large, membership_id=member_id)
    assert portal_acct.is_enabled is True
    assert portal_acct.auto_grant_assets is True
    assert PortalAssetGrant.objects.unscoped().filter(portal_account=portal_acct).count() == 30
    # Query count must stay flat regardless of active asset count.
    assert abs(len(ctx_large) - len(ctx_small)) <= 2

    # Updating an existing staff member to client_requester also provisions grants cleanly.
    resp_staff = client_large.post(
        "/api/v1/members/",
        {
            "email": "staff-converted@def001.test",
            "full_name": "Converted Staff",
            "role_ids": [str(Role.objects.unscoped().get(organization=org_large, system_key="technician").pk)],
        },
        format="json",
    )
    assert resp_staff.status_code == 201
    staff_id = resp_staff.data["id"]
    resp_patch = client_large.patch(
        f"/api/v1/members/{staff_id}/",
        {"role_ids": [str(role_large.pk)]},
        format="json",
    )
    assert resp_patch.status_code == 200
    assert (
        PortalAssetGrant.objects.unscoped()
        .filter(portal_account__organization=org_large, portal_account__membership_id=staff_id)
        .count()
        == 30
    )


@pytest.mark.django_db
def test_def_002_verify_asset_rejects_unknown_tag_and_empty_payload(p3, as_user):
    """DEF-002: verify-asset returns 404 on unknown asset_tag and 400 on empty input."""
    wo = _create_in_progress_work_order(p3)
    client = as_user(p3["tech"].user, p3["org"])
    url = f"/api/v1/workspace/jobs/{wo.pk}/verify-asset/"

    resp_unknown = client.post(url, {"asset_tag": "WRONG-TAG-XYZ"}, format="json")
    assert resp_unknown.status_code == 404
    assert resp_unknown.data["verified"] is False
    assert resp_unknown.data["matched"] is False

    resp_empty_obj = client.post(url, {}, format="json")
    assert resp_empty_obj.status_code == 400
    assert resp_empty_obj.data["verified"] is False
    assert resp_empty_obj.data["matched"] is False

    resp_blank_tag = client.post(url, {"asset_tag": "   "}, format="json")
    assert resp_blank_tag.status_code == 400
    assert resp_blank_tag.data["verified"] is False
    assert resp_blank_tag.data["matched"] is False

    resp_mismatch = client.post(url, {"asset_tag": p3["asset2"].asset_tag}, format="json")
    assert resp_mismatch.status_code == 200
    assert resp_mismatch.data["verified"] is True
    assert resp_mismatch.data["matched"] is False

    resp_match = client.post(url, {"asset_tag": p3["asset"].asset_tag}, format="json")
    assert resp_match.status_code == 200
    assert resp_match.data["verified"] is True
    assert resp_match.data["matched"] is True


@pytest.mark.django_db
def test_def_003_platform_user_create_requires_explicit_role(platform_admin, make_org, as_user):
    """DEF-003: Platform user provisioning rejects omitted/blank role instead of granting super_admin."""
    org = make_org("Platform Role Org", "owner@def003.test")
    client = as_user(platform_admin)

    resp_global = client.post(
        "/api/v1/platform/users/",
        {
            "organization": str(org.pk),
            "email": "no-role-global@def003.test",
            "full_name": "No Role Global",
        },
        format="json",
    )
    assert resp_global.status_code == 400
    assert not User.objects.filter(email="no-role-global@def003.test").exists()

    resp_nested = client.post(
        f"/api/v1/platform/organizations/{org.pk}/users/",
        {
            "email": "blank-role-nested@def003.test",
            "full_name": "Blank Role Nested",
            "role": "",
        },
        format="json",
    )
    assert resp_nested.status_code == 400
    assert not User.objects.filter(email="blank-role-nested@def003.test").exists()

    resp_valid = client.post(
        f"/api/v1/platform/organizations/{org.pk}/users/",
        {
            "email": "tech-explicit@def003.test",
            "full_name": "Explicit Tech",
            "role": "technician",
        },
        format="json",
    )
    assert resp_valid.status_code == 201
    assert resp_valid.data["email"] == "tech-explicit@def003.test"
    member = Membership.objects.get(organization=org, user__email="tech-explicit@def003.test")
    assert list(member.membership_roles.values_list("role__system_key", flat=True)) == ["technician"]


@pytest.mark.django_db
def test_def_004_inspection_endpoints_require_inspection_permission(make_org, make_member, make_site, make_asset, as_user):
    """DEF-004: stores_manager and service_manager without inspection permissions receive 403 on inspections."""
    org = make_org("Inspection RBAC Org", "owner@def004.test")
    site = make_site(org, "S-INSP", "Inspection Site")
    asset = make_asset(org, site, "AST-INSP-01")
    owner_member = _owner_membership(org)

    template = checklist_services.create_template(
        org,
        actor=owner_member.user,
        name="Safety Pre-Check",
        description="Standard pre-start safety verification checklist",
    )
    checklist_services.add_item(
        template,
        prompt="Guard rails intact",
        item_type=ChecklistItem.ItemType.BOOLEAN,
        required=True,
        actor=owner_member.user,
    )
    template = checklist_services.activate_template(template, actor=owner_member.user)
    insp = checklist_services.start_inspection(
        org,
        template=template,
        membership=owner_member,
        actor=owner_member.user,
        asset=asset,
    )

    stores = make_member(org, "stores@def004.test", "stores_manager")
    svc_mgr = make_member(org, "svcmgr@def004.test", "service_manager")
    supervisor = make_member(org, "sup@def004.test", "supervisor")
    technician = make_member(org, "tech@def004.test", "technician")

    for denied_member in (stores, svc_mgr):
        denied_client = as_user(denied_member.user, org)
        assert denied_client.get("/api/v1/inspections/").status_code == 403
        assert denied_client.get(f"/api/v1/inspections/{insp.pk}/").status_code == 403

    sup_client = as_user(supervisor.user, org)
    assert sup_client.get("/api/v1/inspections/").status_code == 200
    assert sup_client.get(f"/api/v1/inspections/{insp.pk}/").status_code == 200

    # Technician has inspection.execute only: can list, sees 404 on unassigned owner inspection, 200 on own inspection.
    tech_insp = checklist_services.start_inspection(
        org,
        template=template,
        membership=technician,
        actor=technician.user,
        asset=asset,
    )
    tech_client = as_user(technician.user, org)
    assert tech_client.get("/api/v1/inspections/").status_code == 200
    assert tech_client.get(f"/api/v1/inspections/{insp.pk}/").status_code == 404
    assert tech_client.get(f"/api/v1/inspections/{tech_insp.pk}/").status_code == 200


@pytest.mark.django_db
def test_def_005_logout_revokes_only_caller_session(make_org, make_member):
    """DEF-005: Logging out session B blacklists only session B while preserving session A."""
    cache.clear()
    AxesProxyHandler.reset_attempts()
    AccessAttempt.objects.all().delete()

    org = make_org("Session Isolation Org", "owner@def005.test")
    member = make_member(org, "multi-session@def005.test", "technician")

    anon = APIClient()
    login_a = anon.post(
        "/api/v1/auth/token/",
        {"email": member.user.email, "password": PASSWORD},
        format="json",
    )
    login_b = anon.post(
        "/api/v1/auth/token/",
        {"email": member.user.email, "password": PASSWORD},
        format="json",
    )
    assert login_a.status_code == 200
    assert login_b.status_code == 200
    tokens_a = login_a.json()
    tokens_b = login_b.json()

    client_b = APIClient()
    client_b.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens_b['access']}")
    logout_resp = client_b.post("/api/v1/auth/logout/", {"refresh": tokens_b["refresh"]}, format="json")
    assert logout_resp.status_code == 200

    # Caller session B is revoked (both access and refresh).
    assert client_b.get("/api/v1/auth/me/").status_code == 401
    assert anon.post("/api/v1/auth/token/refresh/", {"refresh": tokens_b["refresh"]}, format="json").status_code == 401

    # Peer session A continues working normally.
    client_a = APIClient()
    client_a.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens_a['access']}")
    assert client_a.get("/api/v1/auth/me/").status_code == 200
    refresh_a = anon.post("/api/v1/auth/token/refresh/", {"refresh": tokens_a["refresh"]}, format="json")
    assert refresh_a.status_code == 200
    assert "access" in refresh_a.json()

    cache.clear()
    AxesProxyHandler.reset_attempts()
    AccessAttempt.objects.all().delete()


@pytest.mark.django_db
def test_def_006_pm_compliance_rejects_inverted_date_range(p3, as_user):
    """DEF-006: /maintenance-cycles/compliance/ rejects start_date > end_date with HTTP 400."""
    client = as_user(p3["planner"].user, p3["org"])

    resp_bad = client.get("/api/v1/maintenance-cycles/compliance/?start_date=2026-12-31&end_date=2026-01-01")
    assert resp_bad.status_code == 400
    assert resp_bad.json()["error"]["code"] == "invalid_date_range"

    resp_ok = client.get("/api/v1/maintenance-cycles/compliance/?start_date=2026-01-01&end_date=2026-01-31")
    assert resp_ok.status_code == 200


@pytest.mark.django_db
def test_def_007_shift_duration_hours_schema_matches_numeric_runtime(make_org, make_site, as_user):
    """DEF-007: Shift.duration_hours is a numeric float at runtime and typed as number in OpenAPI schema."""
    clear_cached_schema()
    cache.clear()
    try:
        org = make_org("Shift Schema Org", "owner@def007.test")
        site = make_site(org, "S-SHFT", "Shift Site")
        owner = _owner_membership(org)
        shift = Shift.objects.create(
            organization=org,
            site=site,
            name="Day Shift",
            code="DAY-01",
            start_time=datetime.time(8, 0),
            end_time=datetime.time(16, 0),
        )
        client = as_user(owner.user, org)

        resp_shift = client.get(f"/api/v1/workspace/shifts/{shift.pk}/")
        assert resp_shift.status_code == 200
        assert isinstance(resp_shift.data["duration_hours"], float)
        assert resp_shift.data["duration_hours"] == 8.0

        resp_schema = client.get("/api/v1/schema/?format=json", HTTP_ACCEPT="application/json")
        assert resp_schema.status_code == 200
        schema_doc = json.loads(resp_schema.content.decode("utf-8"))
        shift_props = schema_doc["components"]["schemas"]["Shift"]["properties"]
        assert shift_props["duration_hours"]["type"] == "number"
    finally:
        clear_cached_schema()
        cache.clear()


@pytest.mark.django_db
def test_def_008_coverage_agreement_rejects_redundant_state_transitions(p3, as_user):
    """DEF-008: Repeating deactivate or reactivate on a coverage agreement returns HTTP 409."""
    owner_member = _owner_membership(p3["org"])
    provider = contract_services.create_provider(
        p3["org"],
        name="Apex Service Provider",
        actor=owner_member.user,
    )
    today = datetime.date.today()
    agreement = contract_services.create_agreement(
        p3["org"],
        kind="AMC",
        reference="AG-DEF008",
        title="Compressor Annual Maintenance",
        provider=provider,
        site=p3["site"],
        start_date=today,
        end_date=today + timedelta(days=90),
        assets=[p3["asset"]],
        actor=owner_member.user,
    )
    client = as_user(owner_member.user, p3["org"])

    resp_deact_1 = client.post(
        f"/api/v1/coverage-agreements/{agreement.pk}/deactivate/",
        {"reason": "Temporary contract hold"},
        format="json",
    )
    assert resp_deact_1.status_code == 200
    assert resp_deact_1.data["is_active"] is False

    resp_deact_2 = client.post(
        f"/api/v1/coverage-agreements/{agreement.pk}/deactivate/",
        {"reason": "Repeated hold"},
        format="json",
    )
    assert resp_deact_2.status_code == 409
    assert resp_deact_2.json()["error"]["code"] == "already_inactive"

    resp_react_1 = client.post(f"/api/v1/coverage-agreements/{agreement.pk}/reactivate/", {}, format="json")
    assert resp_react_1.status_code == 200
    assert resp_react_1.data["is_active"] is True

    resp_react_2 = client.post(f"/api/v1/coverage-agreements/{agreement.pk}/reactivate/", {}, format="json")
    assert resp_react_2.status_code == 409
    assert resp_react_2.json()["error"]["code"] == "already_active"


@pytest.mark.django_db
def test_def_009_close_endpoint_invalid_state_error_mentions_closed(p3, as_user):
    """DEF-009: /close/ on non-reviewable work order says closed instead of reviewed."""
    wo = _create_in_progress_work_order(p3)
    client = as_user(p3["sup"].user, p3["org"])

    resp_close = client.post(
        f"/api/v1/work-orders/{wo.pk}/close/",
        {"comment": "Attempting premature closure"},
        format="json",
    )
    assert resp_close.status_code == 409
    close_msg = resp_close.json()["error"]["message"].lower()
    assert "closed" in close_msg
    assert "can be reviewed" not in close_msg

    resp_reject = client.post(
        f"/api/v1/work-orders/{wo.pk}/review/",
        {"approved": False, "notes": "Returning for additional rework"},
        format="json",
    )
    assert resp_reject.status_code == 409
    reject_msg = resp_reject.json()["error"]["message"].lower()
    assert "reviewed" in reject_msg
