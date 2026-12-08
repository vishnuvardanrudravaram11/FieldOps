"""Regression tests for FieldOps_Nexus_Complete_Backend_API_Testing_Report_E_R defects."""

from datetime import timedelta
from decimal import Decimal

import pytest
from axes.handlers.proxy import AxesProxyHandler
from axes.models import AccessAttempt
from django.core.cache import cache
from django.test import RequestFactory
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.core.middleware import RequestIdMiddleware
from apps.incidents import services as incident_services
from apps.notifications.models import Notification
from apps.rbac.models import Role
from apps.sla import services as sla_services
from apps.sla.models import SLAProfile, SLATarget
from apps.workorders import services as wo_services
from apps.workorders.models import WorkOrder
from tests.conftest import PASSWORD


@pytest.mark.django_db
def test_def001_logout_without_auth_header_and_invalid_refresh_returns_401():
    """DEF-001: POST /api/v1/auth/logout/ without Authorization header rejects invalid refresh with 401."""
    client = APIClient()
    resp = client.post("/api/v1/auth/logout/", {"refresh": "***"}, format="json")
    assert resp.status_code == 401


@pytest.mark.django_db
def test_def003_openapi_declares_min_length_for_name_and_title_schemas():
    """DEF-003: OpenAPI request schemas declare minLength matching backend minimum length rules."""
    schema = SchemaGenerator().get_schema(request=None, public=True)
    schemas = schema["components"]["schemas"]

    assert schemas["ServiceRequestWriteRequest"]["properties"]["title"]["minLength"] == 3
    assert schemas["PlanWriteRequest"]["properties"]["name"]["minLength"] == 3
    assert schemas["TemplateWriteRequest"]["properties"]["name"]["minLength"] == 3
    assert schemas["ProfileWriteRequest"]["properties"]["name"]["minLength"] == 3
    assert schemas["AgreementWriteRequest"]["properties"]["title"]["minLength"] == 3
    assert schemas["ProviderWriteRequest"]["properties"]["name"]["minLength"] == 2


@pytest.mark.django_db
def test_def004_request_comment_wrong_field_type_returns_400(org_a, site_a1, owner_a, make_asset, make_member, as_user):
    """DEF-004: POST /api/v1/requests/{id}/comments/ with non-string body returns 400 instead of 500."""
    asset = make_asset(org_a, site_a1, "AST-DEF004")
    reporter = make_member(org_a, "rep.def004@alpha.test", "technician")
    sr = incident_services.create_request(
        org_a, asset=asset, reporter=reporter, actor=reporter.user, title="Comment type error"
    )
    client = as_user(owner_a, org_a)
    resp = client.post(f"/api/v1/requests/{sr.pk}/comments/", {"body": {"x": [1]}}, format="json")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "validation_failed"


@pytest.mark.django_db
def test_def005_work_order_transition_wrong_action_type_returns_400(p3, owner_a, as_user):
    """DEF-005: POST /api/v1/work-orders/{id}/transition/ with non-string action returns 400 instead of 500."""
    wo = wo_services.create_work_order(
        p3["org"],
        site_id=p3["site"].pk,
        asset=p3["asset"],
        actor=owner_a,
        membership=p3["ops"],
        title="Transition type error test",
        work_type=WorkOrder.WorkType.PREVENTIVE,
        priority=WorkOrder.Priority.HIGH,
    )
    client = as_user(owner_a, p3["org"])
    resp = client.post(f"/api/v1/work-orders/{wo.pk}/transition/", {"action": {"x": [1]}}, format="json")
    assert resp.status_code == 400


@pytest.mark.django_db
def test_def006_contract_provider_accepts_unicode_letters(org_a, owner_a, as_user):
    """DEF-006: POST /api/v1/contract-providers/ accepts and preserves Unicode letters in name."""
    client = as_user(owner_a, org_a)
    unicode_name = "QA Café Zoë Ünï TDM"
    resp = client.post("/api/v1/contract-providers/", {"name": unicode_name}, format="json")
    assert resp.status_code == 201, resp.content
    assert resp.json()["name"] == unicode_name


@pytest.mark.django_db
def test_def007_notification_read_schema_has_no_request_body(org_a, owner_a, as_user):
    """DEF-007: POST /api/v1/notifications/{id}/read/ declares no requestBody in OpenAPI schema."""
    schema = SchemaGenerator().get_schema(request=None, public=True)
    read_op = schema["paths"]["/api/v1/notifications/{id}/read/"]["post"]
    assert "requestBody" not in read_op

    n = Notification.objects.create(
        organization=org_a, recipient=owner_a, title="Notice", body="Check read"
    )
    client = as_user(owner_a, org_a)
    resp = client.post(f"/api/v1/notifications/{n.pk}/read/")
    assert resp.status_code == 200


@pytest.mark.django_db
def test_def008_token_login_does_not_trim_trailing_space_in_password(org_a, owner_a):
    """DEF-008: POST /api/v1/auth/token/ rejects correct password with trailing whitespace (401)."""
    cache.clear()
    AxesProxyHandler.reset_attempts()
    AccessAttempt.objects.all().delete()
    try:
        client = APIClient()
        resp = client.post(
            "/api/v1/auth/token/",
            {"email": owner_a.email, "password": f"{PASSWORD} "},
            format="json",
        )
        assert resp.status_code == 401
    finally:
        cache.clear()
        AxesProxyHandler.reset_attempts()
        AccessAttempt.objects.all().delete()


@pytest.mark.django_db
def test_def010_create_member_rejects_weak_password(org_a, owner_a, as_user):
    """DEF-010: POST /api/v1/members/ rejects weak password '123' with HTTP 400."""
    tech_role = Role.objects.unscoped().get(organization=org_a, system_key="technician")
    client = as_user(owner_a, org_a)
    resp = client.post(
        "/api/v1/members/",
        {
            "email": "weak.pw@alpha.test",
            "full_name": "Weak Password",
            "password": "123",
            "role_ids": [str(tech_role.pk)],
        },
        format="json",
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "validation_failed"


@pytest.mark.django_db
def test_def011_oversized_json_payload_rejected(org_a, owner_a, as_user):
    """DEF-011: Oversized (~1.5 MB) JSON request to POST /api/v1/sites/ is rejected with 400 or 413."""
    huge_desc = "A" * (1500 * 1024)
    # 1. Middleware rejects > 1 MB JSON request via Content-Length with 413
    req = RequestFactory().post(
        "/api/v1/sites/",
        data=f'{{"code":"BIG1","name":"Big Site","description":"{huge_desc}"}}',
        content_type="application/json",
    )
    mw = RequestIdMiddleware(lambda r: None)
    mw_resp = mw(req)
    assert mw_resp.status_code == 413

    # 2. Serializer also enforces field max_length (400) if called directly
    client = as_user(owner_a, org_a)
    resp = client.post(
        "/api/v1/sites/",
        {"code": "BIG1", "name": "Big Site", "description": huge_desc},
        format="json",
    )
    assert resp.status_code in (400, 413)


@pytest.mark.django_db
def test_def012_work_order_free_text_fields_accept_digits_and_punctuation(p3, as_user):
    """DEF-012: WO notes, labor description, and cancel reason accept realistic alphanumeric text."""
    client = as_user(p3["tech"].user, p3["org"])
    t_start = timezone.now() + timedelta(hours=1)
    wo = wo_services.create_work_order(
        p3["org"],
        site_id=p3["site"].pk,
        asset=p3["asset"],
        actor=p3["ops"].user,
        membership=p3["ops"],
        title="Pump maintenance",
        work_type=WorkOrder.WorkType.PREVENTIVE,
        priority=WorkOrder.Priority.HIGH,
    )
    wo = wo_services.plan_work_order(
        wo,
        membership=p3["planner"],
        actor=p3["planner"].user,
        work_type=WorkOrder.WorkType.PREVENTIVE,
        priority=WorkOrder.Priority.HIGH,
        planned_start=t_start,
        planned_end=t_start + timedelta(hours=2),
        estimated_hours=Decimal("1.50"),
        due_at=t_start + timedelta(days=1),
    )
    wo = wo_services.assign_work_order(
        wo,
        membership=p3["planner"],
        actor=p3["planner"].user,
        assignee_id=p3["tech"].pk,
        scheduled_start=t_start,
        scheduled_end=t_start + timedelta(hours=2),
    )
    wo = wo_services.dispatch_work_order(wo, membership=p3["planner"], actor=p3["planner"].user)
    wo = wo_services.start_work_order(wo, membership=p3["tech"], actor=p3["tech"].user)

    r_note = client.post(
        f"/api/v1/work-orders/{wo.pk}/notes/",
        {"text": "Replaced bearing 6205 at 14:30"},
        format="json",
    )
    assert r_note.status_code in (200, 201), r_note.content

    r_labor = client.post(
        f"/api/v1/work-orders/{wo.pk}/labor/",
        {
            "work_date": timezone.localdate().isoformat(),
            "hours": "2.00",
            "description": "Inspected 3 pumps, 2 hrs",
        },
        format="json",
    )
    assert r_labor.status_code in (200, 201), r_labor.content

    # Pure digits must still be rejected
    r_pure_digits = client.post(
        f"/api/v1/work-orders/{wo.pk}/notes/",
        {"text": "12345678"},
        format="json",
    )
    assert r_pure_digits.status_code == 400

    # Cancel reason accepts digits too
    owner_client = as_user(p3["ops"].user, p3["org"])
    r_cancel = owner_client.post(
        f"/api/v1/work-orders/{wo.pk}/cancel/",
        {"reason": "Duplicate of WO-1234"},
        format="json",
    )
    assert r_cancel.status_code == 200, r_cancel.content


@pytest.mark.django_db
def test_def013_sla_remove_target_honours_id_field(org_a, owner_a, as_user):
    """DEF-013: POST /api/v1/sla-profiles/{id}/targets/remove/ accepts target UUID 'id'."""
    profile = sla_services.create_profile(
        org_a,
        name="QA SLA Target Remove",
        applies_to=SLAProfile.AppliesTo.REQUEST,
        actor=owner_a,
    )
    target = sla_services.set_target(
        profile,
        priority="HIGH",
        response_minutes=30,
        resolution_minutes=240,
        actor=owner_a,
    )
    client = as_user(owner_a, org_a)
    resp = client.post(
        f"/api/v1/sla-profiles/{profile.pk}/targets/remove/",
        {"id": str(target.pk)},
        format="json",
    )
    assert resp.status_code == 200, resp.content
    assert not SLATarget.objects.filter(pk=target.pk).exists()
