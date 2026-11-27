"""Regression tests for FieldOps Nexus Complete Backend API Testing Report E R (3) (2026-11-27).

Covers all 5 defect items:
- DEF-001 (API-TECHNICIAN-319): Repeated DELETE /api/v1/workspace/shifts/{id}/ returns 404 JSON envelope.
- DEF-002 (API-PLATFORMAD-095): Malformed UUID on /api/v1/platform/organizations/{bad}/ returns 404 (not 405).
- DEF-003 (API-INVENTORYS-538): Decimal quantity 0.125 preserves 3 decimal places in both ledger and balance,
  and migration inventory/0005 reconciles legacy NUMERIC(14, 2) columns to NUMERIC(14, 3).
- DEF-004 (API-AUTHENTICA-083): Login lockout enforces 429 after 5 failed attempts behind Render+Cloudflare proxies
  without weakening local Nginx spoofing protection.
- DEF-005 (API-TECHNICIAN-108): O(1) query scaling on contracts/agreements export & technician job detail, and
  ORM-free audit log export without actor JOIN.
"""
import datetime
import importlib
import uuid
from decimal import Decimal

import pytest
from axes.models import AccessAttempt
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache, caches
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.api import _FALLBACK_THROTTLE_CACHE
from apps.accounts.models import User
from apps.assets.models import AssetMeter, AssetMeterReading
from apps.contracts import services as contract_services
from apps.contracts.models import CoverageAgreement
from apps.core.net import client_ip
from apps.files.models import Attachment
from apps.inventory import services as inv_services
from apps.sites.models import Shift as SiteShift
from apps.tenancy.models import Membership
from apps.workorders import services as wo_services
from apps.workorders.models import WorkOrder
from apps.workspace.models import Shift as WorkspaceShift

pytestmark = pytest.mark.django_db


def _count_queries(ctx: CaptureQueriesContext) -> int:
    return sum(
        1
        for q in ctx.captured_queries
        if not q["sql"].lstrip().upper().startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
    )


def test_def001_repeated_delete_workspace_shift_returns_404(org_a, site_a1, owner_a, as_user):
    client = as_user(owner_a, org_a)

    ws_shift = WorkspaceShift.objects.create(
        organization=org_a,
        site=site_a1,
        code="R3-WS-SH",
        name="Round3 Workspace Shift",
        start_time=datetime.time(8, 0),
        end_time=datetime.time(16, 0),
        is_active=True,
    )
    site_shift = SiteShift.objects.create(
        organization=org_a,
        site=site_a1,
        code="R3-SITE-SH",
        name="Round3 Site Shift",
        start_time=datetime.time(9, 0),
        end_time=datetime.time(17, 0),
        is_active=True,
    )

    for shift, model_cls in ((ws_shift, WorkspaceShift), (site_shift, SiteShift)):
        r1 = client.delete(f"/api/v1/workspace/shifts/{shift.pk}/")
        assert r1.status_code == 204
        assert not model_cls.objects.get(pk=shift.pk).is_active

        r2 = client.delete(f"/api/v1/workspace/shifts/{shift.pk}/")
        assert r2.status_code == 404
        assert r2.json()["error"]["code"] == "not_found"


def test_def002_platform_org_malformed_id_returns_404_never_405(org_a, platform_admin, as_user):
    client = as_user(platform_admin)

    for bad_id in ("not-a-uuid", "not-a-valid-uuid", "aaaa-bbbb", "12345"):
        for method in ("post", "put", "get", "patch", "delete"):
            r = getattr(client, method)(f"/api/v1/platform/organizations/{bad_id}/", {}, format="json")
            assert r.status_code == 404, f"{method.upper()} /{bad_id}/ -> {r.status_code}: {r.content}"
            assert r.json()["error"]["code"] == "not_found"

        for sub in ("status", "set_status", "users"):
            r_sub = client.post(f"/api/v1/platform/organizations/{bad_id}/{sub}/", {}, format="json")
            assert r_sub.status_code == 404, f"POST /{bad_id}/{sub}/ -> {r_sub.status_code}"
            assert r_sub.json()["error"]["code"] == "not_found"

    # Regression: valid UUID unsupported PUT still returns 405; valid POST status returns 200
    assert client.put(f"/api/v1/platform/organizations/{uuid.uuid4()}/", {}, format="json").status_code == 405
    r_ok = client.post(
        f"/api/v1/platform/organizations/{org_a.pk}/status/",
        {"active": False, "reason": "Round3 check"},
        format="json",
    )
    assert r_ok.status_code == 200


def test_def003_inventory_0_125_precision(org_a, site_a1, owner_a, as_user):
    client = as_user(owner_a, org_a)
    wh = inv_services.create_warehouse(org_a, site=site_a1, code="R3-WH", name="R3 WH", actor=owner_a)
    part = inv_services.create_part(org_a, part_number="R3-PART-1", name="R3 Part", actor=owner_a)

    r1 = client.post(
        "/api/v1/stock-balances/receive/",
        {"warehouse": str(wh.pk), "part": str(part.pk), "quantity": "10.000"},
        format="json",
    )
    assert r1.status_code == 201
    r2 = client.post(
        "/api/v1/stock-balances/receive/",
        {"warehouse": str(wh.pk), "part": str(part.pk), "quantity": "0.125"},
        format="json",
    )
    assert r2.status_code == 201
    assert r2.json()["on_hand_after"] == "10.125"

    r_bal = client.get(f"/api/v1/stock-balances/?warehouse={wh.pk}&part={part.pk}")
    assert r_bal.status_code == 200
    bal_row = r_bal.json()["results"][0]
    assert bal_row["on_hand"] == "10.125"
    assert bal_row["available"] == "10.125"


@pytest.mark.django_db(transaction=True)
def test_def003_migration_0005_reconciles_legacy_numeric_scale():
    mig_mod = importlib.import_module("apps.inventory.migrations.0005_reconcile_decimal_precision")
    sql_block = mig_mod.Migration.operations[0].sql
    with connection.cursor() as cur:
        cur.execute(
            "ALTER TABLE inventory_stockbalance "
            "ALTER COLUMN on_hand TYPE NUMERIC(14, 2) USING on_hand::numeric(14, 2);"
        )
        cur.execute(
            "SELECT numeric_precision, numeric_scale FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'inventory_stockbalance' "
            "AND column_name = 'on_hand';"
        )
        assert cur.fetchone() == (14, 2)

        cur.execute(sql_block)

        cur.execute(
            "SELECT numeric_precision, numeric_scale FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'inventory_stockbalance' "
            "AND column_name = 'on_hand';"
        )
        assert cur.fetchone() == (14, 3)


def test_def004_auth_lockout_enforced_behind_render_cloudflare_proxies(db):
    try:
        caches["login_throttle"].clear()
    except Exception:
        pass
    cache.clear()
    _FALLBACK_THROTTLE_CACHE.clear()
    AccessAttempt.objects.all().delete()

    email = f"r3-lockout-{uuid.uuid4().hex[:6]}@example.com"
    User.objects.create_user(email=email, password="ValidPassword!23", is_active=True)
    client = APIClient()

    with override_settings(
        AXES_ENABLED=True,
        AXES_FAILURE_LIMIT=5,
        TRUSTED_PROXY_COUNT=1,
        TRUST_CLOUDFLARE_HEADERS=True,
    ):
        statuses = []
        for i in range(6):
            r = client.post(
                "/api/v1/auth/token/",
                {"email": email, "password": f"WrongPassword!{i}"},
                format="json",
                HTTP_X_FORWARDED_FOR=f"198.51.100.42, 172.71.94.{10 + i}",
                HTTP_CF_CONNECTING_IP="198.51.100.42",
            )
            statuses.append(r.status_code)
        assert statuses == [401, 401, 401, 401, 401, 429], statuses

        # 7th request with CORRECT password via another Cloudflare edge IP MUST remain locked out
        r_good = client.post(
            "/api/v1/auth/token/",
            {"email": email, "password": "ValidPassword!23"},
            format="json",
            HTTP_X_FORWARDED_FOR="198.51.100.42, 172.71.94.99",
            HTTP_CF_CONNECTING_IP="198.51.100.42",
        )
        assert r_good.status_code == 429

    # Spoofing protection preserved when TRUST_CLOUDFLARE_HEADERS is disabled (local Nginx / untrusted host)
    req = RequestFactory().get(
        "/",
        REMOTE_ADDR="172.21.0.7",
        HTTP_CF_CONNECTING_IP="1.2.3.4",
        HTTP_X_FORWARDED_FOR="1.1.1.1, 203.0.113.10",
    )
    with override_settings(TRUSTED_PROXY_COUNT=1, TRUST_CLOUDFLARE_HEADERS=False):
        assert client_ip(req) == "203.0.113.10"
    with override_settings(TRUSTED_PROXY_COUNT=0, TRUST_CLOUDFLARE_HEADERS=True):
        assert client_ip(req) == "172.21.0.7"


def test_def005_exports_and_job_detail_query_efficiency(org_a, site_a1, owner_a, make_asset, make_member, as_user):
    client = as_user(owner_a, org_a)
    provider = contract_services.create_provider(org_a, name="R3 OEM", actor=owner_a)
    asset = make_asset(org_a, site_a1, "R3-WO-AST")
    ct_ag = ContentType.objects.get_for_model(CoverageAgreement)

    def _seed_agreement(idx: int):
        ag_asset = make_asset(org_a, site_a1, f"R3-AST-{idx}")
        ag = contract_services.create_agreement(
            org_a,
            kind="WARRANTY",
            reference=f"R3-WAR-{idx}",
            title=f"R3 Agreement {idx}",
            provider=provider,
            site=site_a1,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2027, 1, 1),
            assets=[ag_asset],
            actor=owner_a,
        )
        Attachment.objects.create(
            organization=org_a,
            content_type=ct_ag,
            object_id=str(ag.pk),
            original_name=f"doc-{idx}.pdf",
            mime_type="application/pdf",
            size=16,
            sha256=f"{idx:064x}",
            file=SimpleUploadedFile(f"doc-{idx}.pdf", b"%PDF-1.4\n%%EOF\n", content_type="application/pdf"),
            uploaded_by=owner_a,
        )
        return ag

    for i in range(2):
        _seed_agreement(i)

    # Warm ContentType cache
    assert client.get("/api/v1/contracts/export/?format=csv").status_code == 200
    assert client.get("/api/v1/coverage-agreements/export/?format=csv").status_code == 200

    with CaptureQueriesContext(connection) as c_2:
        r_c2 = client.get("/api/v1/contracts/export/?format=csv")
    assert r_c2.status_code == 200
    q_c2 = _count_queries(c_2)

    for i in range(2, 8):
        _seed_agreement(i)

    with CaptureQueriesContext(connection) as c_8:
        r_c8 = client.get("/api/v1/coverage-agreements/export/?format=csv")
    assert r_c8.status_code == 200
    assert _count_queries(c_8) == q_c2

    # Job detail query scaling with AssetMeters + AssetMeterReadings & PUT 405 check
    owner_m = Membership.objects.get(organization=org_a, user=owner_a)
    tech_m = make_member(org_a, "r3-tech@alpha.test", "technician")
    wo = wo_services.create_work_order(
        org_a,
        site_id=site_a1.pk,
        asset=asset,
        membership=owner_m,
        actor=owner_a,
        title="R3 Job Detail WO",
        work_type=WorkOrder.WorkType.CORRECTIVE,
        priority=WorkOrder.Priority.HIGH,
    )
    t_start = timezone.now() + datetime.timedelta(hours=1)
    wo = wo_services.plan_work_order(
        wo,
        membership=owner_m,
        actor=owner_a,
        planned_start=t_start,
        planned_end=t_start + datetime.timedelta(hours=3),
        estimated_hours=Decimal("2.00"),
        due_at=t_start + datetime.timedelta(days=1),
    )
    wo = wo_services.assign_work_order(
        wo,
        membership=owner_m,
        actor=owner_a,
        assignee_id=tech_m.pk,
        scheduled_start=t_start,
        scheduled_end=t_start + datetime.timedelta(hours=3),
    )
    wo = wo_services.dispatch_work_order(wo, membership=owner_m, actor=owner_a)
    owner_client = as_user(owner_a, org_a)

    def _seed_meter(idx: int):
        m = AssetMeter.objects.create(
            organization=org_a,
            asset=asset,
            name=f"R3 Meter {idx}",
            unit="hrs",
            is_active=True,
        )
        for r_idx in range(3):
            AssetMeterReading.objects.create(
                organization=org_a,
                meter=m,
                value=Decimal(f"{10 + r_idx}.000"),
                read_at=timezone.now() - datetime.timedelta(hours=r_idx),
                recorded_by=owner_a,
            )

    for i in range(2):
        _seed_meter(i)

    assert owner_client.get(f"/api/v1/workspace/jobs/{wo.pk}/").status_code == 200
    with CaptureQueriesContext(connection) as jm_2:
        rj2 = owner_client.get(f"/api/v1/workspace/jobs/{wo.pk}/")
    assert rj2.status_code == 200
    q_jm2 = _count_queries(jm_2)

    for i in range(2, 6):
        _seed_meter(i)

    with CaptureQueriesContext(connection) as jm_6:
        rj6 = owner_client.get(f"/api/v1/workspace/jobs/{wo.pk}/")
    assert rj6.status_code == 200
    assert _count_queries(jm_6) == q_jm2
    assert rj6.json()["work_order"]["id"] == str(wo.pk)
    assert owner_client.put("/api/v1/workspace/jobs/00000000-0000-4000-8000-000000000000/", {}, format="json").status_code == 405

    # Audit export uses values_list without joining accounts_user
    with CaptureQueriesContext(connection) as aud_ctx:
        r_aud = owner_client.get("/api/v1/audit-logs/export/?export_format=csv")
    assert r_aud.status_code == 200
    assert "text/csv" in r_aud["Content-Type"]
    assert owner_client.get("/api/v1/audit-logs/export/").status_code == 200
    audit_sqls = "\n".join(q["sql"] for q in aud_ctx.captured_queries if "FROM \"audit_auditlog\"" in q["sql"] or "FROM audit_auditlog" in q["sql"])
    assert "JOIN \"accounts_user\"" not in audit_sqls
