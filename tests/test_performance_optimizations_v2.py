"""Regression tests for sub-second API optimization workstreams:

1. Query budgets and O(1) member/inspection scaling across high-cost endpoints.
2. Short-TTL versioned RBAC/membership cache invalidation & cross-tenant fail-closed security.
3. OWASP 2023 Argon2id password hasher configuration and transparent PBKDF2 migration.
"""
from __future__ import annotations

import datetime
import functools
import gzip
import importlib.util
import io
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import openpyxl
import pytest
from axes.models import AccessAttempt, AccessLog
from django.contrib.auth.hashers import Argon2PasswordHasher, PBKDF2PasswordHasher
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.hashers import FieldOpsArgon2PasswordHasher
from apps.accounts.jwt_revocation import invalidate_user_auth_cache, revoke_token_jti, revoke_user_tokens
from apps.accounts.models import User
from apps.assets import hierarchy as asset_hierarchy
from apps.audit import exports as audit_exports
from apps.audit.models import AuditLog
from apps.checklists.models import ChecklistItem, ChecklistTemplate, Finding, Inspection, InspectionResponse
from apps.checklists.workflow import ACTIVE as TEMPLATE_ACTIVE
from apps.checklists.workflow import COMPLETED as INSPECTION_COMPLETED
from apps.contracts import exports as contract_exports
from apps.contracts import services as contract_services
from apps.contracts.models import CoverageAgreement
from apps.dashboards import metrics as dashboard_metrics
from apps.files import services as file_services
from apps.incidents import services as incident_services
from apps.maintenance.models import MaintenancePlan, MaintenanceSchedule
from apps.portal import services as portal_services
from apps.rbac import services as rbac
from apps.rbac.cache import get_membership_rbac_bundle
from apps.sla.models import EscalationRule, SLAProfile, SLATarget
from apps.tenancy import services as tenancy_services
from apps.tenancy.models import Membership
from apps.ui.utils import is_client_membership
from apps.workorders import services as wo_services
from apps.workorders.checklist_adapter import record_external_validation
from config.settings import base as base_settings

from .conftest import PASSWORD

pytestmark = pytest.mark.django_db


def _complete_wo_prerequisites(wo, tech_membership):
    att = file_services.attach(
        SimpleUploadedFile("proof.txt", b"work verified"),
        target=wo,
        organization=wo.organization,
        user=tech_membership.user,
        description="Proof",
        read_permission="work_order.view",
    )
    wo_services.add_evidence(wo, membership=tech_membership, actor=tech_membership.user, attachment_id=att.pk)
    wo_services.record_labor(
        wo,
        membership=tech_membership,
        actor=tech_membership.user,
        work_date=datetime.date.today(),
        hours=1,
    )
    wo.checklist_instance_ref = f"test-m08:{wo.pk}"
    record_external_validation(wo, status="COMPLETED", validation_state="VALID", completed_at=timezone.now())
    wo.save(update_fields=[
        "checklist_instance_ref",
        "checklist_status",
        "checklist_validation_state",
        "checklist_completed_at",
        "checklist_validated_at",
        "updated_at",
    ])


def _prepare_in_progress_wo(p3, *, title="Pump repair"):
    org = p3["org"]
    site = p3["site"]
    asset = p3["asset"]
    planner = p3["planner"]
    ops = p3["ops"]
    sup = p3["sup"]
    tech = p3["tech"]

    now = timezone.now()
    wo = wo_services.create_work_order(
        org,
        site=site,
        asset=asset,
        title=title,
        priority="HIGH",
        work_type="CORRECTIVE",
        actor=planner.user,
        membership=planner,
    )
    wo = wo_services.plan_work_order(
        wo,
        membership=planner,
        actor=planner.user,
        planned_start=now + datetime.timedelta(hours=1),
        planned_end=now + datetime.timedelta(hours=3),
        due_at=now + datetime.timedelta(days=1),
        estimated_hours=2,
    )
    wo = wo_services.assign_work_order(wo, membership=sup, actor=sup.user, assignee_id=tech.pk)
    wo = wo_services.dispatch_work_order(wo, membership=ops, actor=ops.user)
    wo = wo_services.transition(wo, "start", actor=tech.user, membership=tech)
    _complete_wo_prerequisites(wo, tech)
    return wo


class TestQueryBudgetsAndScaling:
    def test_platform_create_organization_query_budget(self, platform_admin, as_user):
        cache.clear()
        client = as_user(platform_admin)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.post(
                "/api/v1/platform/organizations/",
                {
                    "name": "Perf Budget Org",
                    "owner_email": "budget.owner@example.test",
                    "owner_name": "Budget Owner",
                },
                format="json",
            )
        assert resp.status_code == 201, resp.data
        # Baseline before optimization was 575 queries; batched RBAC seeding + bulk_create keeps <= 30.
        assert len(ctx) <= 30, f"Expected <= 30 queries, executed {len(ctx)}"

    def test_sla_profiles_list_no_n_plus_1(self, p3, as_user):
        org = p3["org"]
        site = p3["site"]
        sup_role = rbac.system_role_by_key(org, "supervisor")

        def _create_profile(idx: int):
            p = SLAProfile.objects.create(organization=org, name=f"SLA Profile {idx}", applies_to="WORK_ORDER", site=site)
            SLATarget.objects.create(
                organization=org, profile=p, priority="HIGH", response_minutes=60, resolution_minutes=240
            )
            EscalationRule.objects.create(
                organization=org, profile=p, target_kind="RESPONSE", trigger="BREACH", notify_role=sup_role
            )

        client = as_user(p3["ops"].user, org)
        client.get("/api/v1/sla-profiles/")  # warm RBAC & membership cache

        _create_profile(1)
        with CaptureQueriesContext(connection) as ctx_one:
            r1 = client.get("/api/v1/sla-profiles/")
        assert r1.status_code == 200

        for idx in range(2, 7):
            _create_profile(idx)
        with CaptureQueriesContext(connection) as ctx_six:
            r6 = client.get("/api/v1/sla-profiles/")
        assert r6.status_code == 200
        assert len(ctx_six) <= 6, f"Expected <= 6 queries, executed {len(ctx_six)}"
        assert len(ctx_six) == len(ctx_one)

    def test_incident_comments_list_no_n_plus_1(self, p3, as_user):
        org = p3["org"]
        sr = incident_services.create_request(
            org,
            asset=p3["asset"],
            reporter=p3["ops"],
            actor=p3["ops"].user,
            title="Seal leaking",
            description="Oil drip around primary housing",
            severity="HIGH",
        )
        for i in range(8):
            incident_services.add_comment(sr, actor=p3["ops"].user, body=f"Comment #{i}", is_internal=False)

        client = as_user(p3["ops"].user, org)
        client.get("/api/v1/assets/")  # warm cache
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(f"/api/v1/incidents/{sr.pk}/comments/")
        assert resp.status_code == 200
        assert len(ctx) <= 4, f"Expected <= 4 queries, executed {len(ctx)}"

    def test_audit_evidence_package_o1_inspections(self, p3, as_user):
        org = p3["org"]
        site = p3["site"]
        asset = p3["asset"]
        planner = p3["planner"]
        wo = wo_services.create_work_order(
            org,
            site=site,
            asset=asset,
            title="Evidence O(1) check",
            priority="MEDIUM",
            work_type="PREVENTIVE",
            actor=planner.user,
            membership=planner,
        )

        def _add_inspection(idx: int):
            tmpl = ChecklistTemplate.objects.create(
                organization=org,
                key=uuid.uuid4(),
                version=1,
                name=f"Checklist {idx}",
                status=TEMPLATE_ACTIVE,
                created_by=planner.user,
            )
            item = ChecklistItem.objects.create(
                organization=org,
                template=tmpl,
                position=1,
                prompt=f"Check point {idx}",
                item_type=ChecklistItem.ItemType.BOOLEAN,
            )
            insp = Inspection.objects.create(
                organization=org,
                template=tmpl,
                work_order=wo,
                asset=asset,
                site=site,
                status=INSPECTION_COMPLETED,
                started_by=p3["tech"],
                completed_by=p3["tech"],
                completed_at=timezone.now(),
            )
            InspectionResponse.objects.create(
                organization=org,
                inspection=insp,
                item=item,
                value_bool=False,
                is_exception=True,
                answered_by=p3["tech"],
                answered_at=timezone.now(),
            )
            Finding.objects.create(
                organization=org,
                inspection=insp,
                item=item,
                work_order=wo,
                asset=asset,
                site=site,
                description=f"Finding #{idx}",
                created_by=p3["tech"].user,
            )

        client = as_user(p3["reader"].user, org)
        assert client.get(f"/api/v1/audit-logs/evidence/?work_order={wo.pk}").status_code == 200  # warm cache & sequences

        _add_inspection(1)
        assert client.get(f"/api/v1/audit-logs/evidence/?work_order={wo.pk}").status_code == 200  # warm cache
        with CaptureQueriesContext(connection) as ctx_one:
            r1 = client.get(f"/api/v1/audit-logs/evidence/?work_order={wo.pk}")
        assert r1.status_code == 200

        for idx in (2, 3, 4):
            _add_inspection(idx)
        with CaptureQueriesContext(connection) as ctx_four:
            r4 = client.get(f"/api/v1/audit-logs/evidence/?work_order={wo.pk}")
        assert r4.status_code == 200
        assert len(ctx_four) <= 26, f"Expected <= 26 queries, executed {len(ctx_four)}"
        assert len(ctx_four) == len(ctx_one)

    def test_work_order_complete_o1_member_scaling(self, p3, make_member, as_user):
        org = p3["org"]
        tech = p3["tech"]
        client = as_user(tech.user, org)
        client.get("/api/v1/workspace/jobs/")  # warm cache

        wo1 = _prepare_in_progress_wo(p3, title="Baseline WO")
        with CaptureQueriesContext(connection) as ctx_base:
            r1 = client.post(
                f"/api/v1/work-orders/{wo1.pk}/complete/",
                {"resolution_notes": "Replaced seals cleanly."},
                format="json",
            )
        assert r1.status_code == 200, r1.data

        # Add 15 extra supervisors & technicians across the org
        for i in range(15):
            make_member(org, f"extra_staff_{i}@alpha.test", "supervisor" if i % 2 == 0 else "technician")

        wo2 = _prepare_in_progress_wo(p3, title="Scaled WO")
        client.get("/api/v1/workspace/jobs/")  # warm cache after member writes
        with CaptureQueriesContext(connection) as ctx_scaled:
            r2 = client.post(
                f"/api/v1/work-orders/{wo2.pk}/complete/",
                {"resolution_notes": "Replaced seals cleanly again."},
                format="json",
            )
        assert r2.status_code == 200, r2.data
        assert len(ctx_scaled) <= 28, f"Expected <= 28 queries, executed {len(ctx_scaled)}"
        assert len(ctx_scaled) == len(ctx_base)

    def test_pm_generate_o1_member_scaling(self, p3, make_member, as_user):
        org = p3["org"]
        site = p3["site"]
        asset = p3["asset"]
        planner = p3["planner"]

        def _make_sched(name: str):
            plan = MaintenancePlan.objects.create(
                organization=org,
                asset=asset,
                site=site,
                name=name,
                priority="MEDIUM",
                created_by=planner.user,
            )
            return MaintenanceSchedule.objects.create(
                organization=org,
                plan=plan,
                trigger_type="TIME",
                frequency="MONTHLY",
                interval_count=1,
                start_date=datetime.date.today(),
                next_due_date=datetime.date.today(),
            )

        client = as_user(planner.user, org)
        client.get("/api/v1/assets/")  # warm cache

        # Warm DocumentSequence first so both runs measure steady-state cycle generation
        sched0 = _make_sched("Warmup PM")
        r0 = client.post(f"/api/v1/maintenance-schedules/{sched0.pk}/generate/", {}, format="json")
        assert r0.status_code == 201, r0.data

        sched1 = _make_sched("Base PM")
        with CaptureQueriesContext(connection) as ctx_base:
            r1 = client.post(f"/api/v1/maintenance-schedules/{sched1.pk}/generate/", {}, format="json")
        assert r1.status_code == 201, r1.data

        # Add 15 extra planners/technicians; query count must stay O(1)
        for i in range(15):
            make_member(org, f"extra_pm_{i}@alpha.test", "maintenance_planner" if i % 2 == 0 else "technician")

        client.get("/api/v1/assets/")  # warm cache after member writes
        sched2 = _make_sched("Scaled PM")
        with CaptureQueriesContext(connection) as ctx_scaled:
            r2 = client.post(f"/api/v1/maintenance-schedules/{sched2.pk}/generate/", {}, format="json")
        assert r2.status_code == 201, r2.data
        assert len(ctx_scaled) == len(ctx_base), f"PM generate scaled with members: {len(ctx_base)} -> {len(ctx_scaled)}"
        assert len(ctx_scaled) <= 85

    def test_auth_token_login_query_budget_and_no_session_write(self, org_a, owner_a):
        client = APIClient()
        with CaptureQueriesContext(connection) as ctx:
            resp = client.post(
                "/api/v1/auth/token/",
                {"email": owner_a.email, "password": PASSWORD},
                format="json",
            )
        assert resp.status_code == 200, resp.data
        assert len(ctx) <= 10, f"Expected <= 10 queries on login, executed {len(ctx)}"
        assert Session.objects.count() == 0
        assert AccessLog.objects.count() == 0

    def test_warm_cache_read_endpoints_query_budgets(self, p3, as_user):
        org = p3["org"]
        client_ops = as_user(p3["ops"].user, org)
        client_ops.get("/api/v1/assets/")  # warm cache

        with CaptureQueriesContext(connection) as ctx_assets:
            r_assets = client_ops.get("/api/v1/assets/")
        assert r_assets.status_code == 200
        assert len(ctx_assets) <= 4, f"Assets list used {len(ctx_assets)} queries"

        with CaptureQueriesContext(connection) as ctx_wo:
            r_wo = client_ops.get("/api/v1/work-orders/")
        assert r_wo.status_code == 200
        assert len(ctx_wo) <= 7, f"Work orders list used {len(ctx_wo)} queries"

        wo = _prepare_in_progress_wo(p3, title="Job Detail WO")
        client_tech = as_user(p3["tech"].user, org)
        client_tech.get("/api/v1/workspace/jobs/")  # warm cache
        with CaptureQueriesContext(connection) as ctx_job:
            r_job = client_tech.get(f"/api/v1/workspace/jobs/{wo.pk}/")
        assert r_job.status_code == 200
        assert len(ctx_job) <= 15, f"Workspace job detail used {len(ctx_job)} queries"


class TestRBACCacheInvalidationAndSecurity:
    def test_revoke_role_permission_immediately_returns_403(self, org_a, owner_a, site_a1, make_member, as_user):
        cache.clear()
        custom_role = rbac.create_role(
            org_a,
            name="Asset Viewer Temp",
            description="Temporary asset viewer",
            permission_codes=["asset.view"],
            actor=owner_a,
        )
        member = make_member(org_a, "revoke_perm@alpha.test", "technician")
        rbac.set_membership_assignments(member, [(custom_role, None)], actor=owner_a)

        client = as_user(member.user, org_a)
        assert client.get("/api/v1/assets/").status_code == 200  # warms cache

        rbac.update_role(
            custom_role,
            name=custom_role.name,
            description=custom_role.description,
            permission_codes=["work_order.view"],  # removed asset.view
            actor=owner_a,
        )
        assert client.get("/api/v1/assets/").status_code == 403

    def test_revoke_membership_assignment_immediately_returns_403(self, org_a, owner_a, make_member, as_user):
        cache.clear()
        member = make_member(org_a, "revoke_assign@alpha.test", "asset_manager")
        client = as_user(member.user, org_a)
        assert client.get("/api/v1/assets/").status_code == 200  # warms cache

        rbac.set_membership_assignments(member, [], actor=owner_a)
        assert client.get("/api/v1/assets/").status_code == 403

    def test_deactivate_membership_immediately_blocks_access(self, org_a, owner_a, make_member, as_user):
        cache.clear()
        member = make_member(org_a, "deact_member@alpha.test", "asset_manager")
        client = as_user(member.user, org_a)
        assert client.get("/api/v1/assets/").status_code == 200  # warms cache

        tenancy_services.set_member_active(member, active=False, actor=owner_a)
        assert client.get("/api/v1/assets/").status_code == 403

    def test_suspend_organization_immediately_blocks_all_cached_members(
        self, org_a, platform_admin, make_member, as_user
    ):
        cache.clear()
        member = make_member(org_a, "org_suspend_cached@alpha.test", "operations_manager")
        client = as_user(member.user, org_a)
        assert client.get("/api/v1/assets/").status_code == 200  # warms cache

        tenancy_services.set_organization_status(
            org_a, active=False, actor=platform_admin, reason="Security hold"
        )
        resp = client.get("/api/v1/assets/")
        assert resp.status_code == 403

        tenancy_services.set_organization_status(org_a, active=True, actor=platform_admin, reason="Cleared")
        assert client.get("/api/v1/assets/").status_code == 200

    def test_portal_account_disable_immediately_reflected(self, org_a, owner_a, make_portal_client):
        cache.clear()
        _user, membership, account = make_portal_client(org_a, email="portal_cache_inv@acme.test")
        assert get_membership_rbac_bundle(membership)["portal_enabled"] is True
        assert is_client_membership(membership) is True

        portal_services.disable_portal_account(account, actor=owner_a)
        refreshed = Membership.objects.for_organization(org_a).get(pk=membership.pk)
        assert get_membership_rbac_bundle(refreshed)["portal_enabled"] is False

        rbac.set_membership_assignments(refreshed, [], actor=owner_a)
        refreshed2 = Membership.objects.for_organization(org_a).get(pk=membership.pk)
        assert is_client_membership(refreshed2) is False

    def test_cross_tenant_cache_isolation(self, org_a, org_b, owner_a, owner_b, as_user):
        cache.clear()
        client_a = as_user(owner_a, org_a)
        assert client_a.get("/api/v1/assets/").status_code == 200  # warms org_a cache

        client_a_cross = as_user(owner_a, org_b)
        assert client_a_cross.get("/api/v1/assets/").status_code == 403

        client_b = as_user(owner_b, org_b)
        assert client_b.get("/api/v1/assets/").status_code == 200  # warms org_b cache

        client_b_cross = as_user(owner_b, org_a)
        assert client_b_cross.get("/api/v1/assets/").status_code == 403


class TestArgon2PasswordHasher:
    def test_base_settings_use_argon2id_owasp_params(self):
        assert base_settings.PASSWORD_HASHERS[0] == "apps.accounts.hashers.FieldOpsArgon2PasswordHasher"
        assert "django.contrib.auth.hashers.PBKDF2PasswordHasher" in base_settings.PASSWORD_HASHERS
        hasher = FieldOpsArgon2PasswordHasher()
        assert hasher.time_cost == 2
        assert hasher.memory_cost == 19456
        assert hasher.parallelism == 1

        encoded = hasher.encode(PASSWORD, hasher.salt())
        assert encoded.startswith("argon2$argon2id$v=19$m=19456,t=2,p=1$")
        assert hasher.verify(PASSWORD, encoded) is True
        assert hasher.verify("WrongPassword1!", encoded) is False

    @override_settings(PASSWORD_HASHERS=base_settings.PASSWORD_HASHERS)
    def test_pbkdf2_user_upgrades_to_argon2id_on_login_and_preserves_lockout(self):
        cache.clear()
        legacy_hasher = PBKDF2PasswordHasher()
        encoded_pbkdf2 = legacy_hasher.encode(PASSWORD, "testsalt1234", iterations=1000000)
        assert encoded_pbkdf2.startswith("pbkdf2_sha256$1000000$")

        user = User.objects.create(
            email="legacy.pbkdf2@example.test",
            full_name="Legacy PBKDF2 User",
            password=encoded_pbkdf2,
            is_active=True,
        )
        client = APIClient()

        # Wrong password rejected without upgrading hash; Axes tracks attempt.
        bad = client.post("/api/v1/auth/token/", {"email": user.email, "password": "Wrong!"}, format="json")
        assert bad.status_code == 401
        user.refresh_from_db()
        assert user.password.startswith("pbkdf2_sha256$1000000$")
        assert AccessAttempt.objects.filter(username=user.email).exists()

        # Valid login succeeds and transparently upgrades stored password to Argon2id.
        ok = client.post("/api/v1/auth/token/", {"email": user.email, "password": PASSWORD}, format="json")
        assert ok.status_code == 200, ok.data
        assert "access" in ok.data and "refresh" in ok.data
        user.refresh_from_db()
        assert user.password.startswith("argon2$argon2id$v=19$m=19456,t=2,p=1$")

        # Subsequent login with upgraded Argon2id hash succeeds cleanly.
        ok2 = client.post("/api/v1/auth/token/", {"email": user.email, "password": PASSWORD}, format="json")
        assert ok2.status_code == 200, ok2.data


class TestGZipCompressionMiddleware:
    def test_gzip_middleware_ordered_after_whitenoise(self):
        mw = base_settings.MIDDLEWARE
        assert "django.middleware.gzip.GZipMiddleware" in mw
        assert "whitenoise.middleware.WhiteNoiseMiddleware" in mw
        assert mw.index("django.middleware.gzip.GZipMiddleware") == (
            mw.index("whitenoise.middleware.WhiteNoiseMiddleware") + 1
        )

    def test_public_html_and_audit_csv_export_gzip_compressed(self, client, org_a, owner_a, as_user):
        raw_home = client.get("/")
        assert raw_home.status_code == 200
        assert not raw_home.headers.get("Content-Encoding")

        gz_home = client.get("/", HTTP_ACCEPT_ENCODING="gzip")
        assert gz_home.status_code == 200
        assert gz_home.headers.get("Content-Encoding") == "gzip"
        assert "Accept-Encoding" in gz_home.headers.get("Vary", "")
        assert len(gz_home.content) < len(raw_home.content) * 0.5
        decompressed_home = gzip.decompress(gz_home.content)
        assert decompressed_home.startswith(b"<!doctype html>")
        assert b"FieldOps Nexus" in decompressed_home

        AuditLog.objects.bulk_create([
            AuditLog(
                organization=org_a,
                actor=owner_a,
                actor_email=owner_a.email,
                action="asset.viewed",
                target_type="asset",
                target_repr=f"ASSET-{i:04d}",
                metadata={"index": i, "payload": "compressed-audit-row-data"},
            )
            for i in range(40)
        ])

        api_client = as_user(owner_a, org_a)
        raw_csv = api_client.get("/api/v1/audit-logs/export/?export_format=csv")
        assert raw_csv.status_code == 200
        gz_csv = api_client.get(
            "/api/v1/audit-logs/export/?export_format=csv",
            HTTP_ACCEPT_ENCODING="gzip",
        )
        assert gz_csv.status_code == 200
        assert gz_csv.headers.get("Content-Encoding") == "gzip"
        assert len(gz_csv.content) < len(raw_csv.content) * 0.6
        decompressed_csv = gzip.decompress(gz_csv.content)
        assert b"compressed-audit-row-data" in decompressed_csv
        assert b"ASSET-0039" in decompressed_csv


class TestExportPerformanceAndIntegrity:
    def test_audit_bulk_xlsx_and_pdf_fast_and_preserve_safety(self, org_a, owner_a):
        AuditLog.objects.bulk_create([
            AuditLog(
                organization=org_a,
                actor=owner_a,
                actor_email=owner_a.email,
                action="work_order.updated" if i else "formula.test",
                target_type="work_order",
                target_repr="=CMD('calc')" if i == 0 else f"WO-{i:04d}",
                metadata={"step": i, "note": "Long telemetry event payload " * 3},
            )
            for i in range(300)
        ])
        qs = AuditLog.objects.filter(organization=org_a).order_by("-created_at")

        expected_rows = qs.count()
        t0 = time.perf_counter()
        exp_xlsx = audit_exports.build("xlsx", qs, org_a, actor=owner_a)
        xlsx_sec = time.perf_counter() - t0
        assert xlsx_sec < 2.0, f"300-row audit XLSX took {xlsx_sec:.2f}s"

        wb = openpyxl.load_workbook(io.BytesIO(exp_xlsx.body), read_only=True)
        try:
            assert "Audit" in wb.sheetnames
            ws = wb["Audit"]
            data_rows = list(ws.iter_rows(values_only=True))
            assert len(data_rows) == expected_rows + 1
            targets = {str(cell) for row in data_rows[1:] for cell in row if cell is not None}
            assert "'=CMD('calc')" in targets
        finally:
            wb.close()

        t1 = time.perf_counter()
        exp_pdf = audit_exports.build("pdf", qs, org_a, actor=owner_a)
        pdf_sec = time.perf_counter() - t1
        assert pdf_sec < 2.0, f"300-row audit PDF took {pdf_sec:.2f}s"
        assert exp_pdf.body.startswith(b"%PDF-")

    def test_contract_bulk_xlsx_and_pdf_fast_paths(self, org_a, site_a1, make_asset, owner_a):
        provider = contract_services.create_provider(org_a, name="Fast Provider", actor=owner_a)
        for i in range(2):
            asset = make_asset(org_a, site_a1, f"FAST-PUMP-{i}", name=f"Fast Pump {i}")
            contract_services.create_agreement(
                org_a,
                kind="WARRANTY",
                reference=f"FAST-WAR-{i}",
                title=f"Fast Warranty {i}",
                provider=provider,
                site=site_a1,
                assets=[asset],
                start_date=datetime.date(2026, 1, 1),
                end_date=datetime.date(2026, 12, 31),
                terms="Standard warranty coverage.",
                actor=owner_a,
            )
        qs = CoverageAgreement.objects.filter(organization=org_a).order_by("reference")
        sample_rows = contract_exports.rows_for(qs, org_a)
        rows = sample_rows * 150  # 300 rows exercises write_only XLSX + chunked PDF
        meta = {
            "organization": org_a.name,
            "exported_by": owner_a.email,
            "filters": "none",
            "count": str(len(rows)),
        }

        t0 = time.perf_counter()
        xlsx_bytes = contract_exports._build_bulk_xlsx(rows, meta)
        xlsx_sec = time.perf_counter() - t0
        assert xlsx_sec < 2.0, f"300-row contract XLSX took {xlsx_sec:.2f}s"
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
        try:
            assert "Warranty Details" in wb.sheetnames
            assert "Export Information" in wb.sheetnames
            ws = wb["Warranty Details"]
            assert ws.freeze_panes == "A2"
            assert ws.max_row == len(rows) + 1
        finally:
            wb.close()

        t1 = time.perf_counter()
        pdf_bytes = contract_exports._build_bulk_pdf(rows, meta, org_a)
        pdf_sec = time.perf_counter() - t1
        assert pdf_sec < 2.0, f"300-row contract PDF took {pdf_sec:.2f}s"
        assert pdf_bytes.startswith(b"%PDF-")


class TestPublicHeroLCPAndDeferredVideo:
    def test_landing_video_waits_for_user_interaction(self):
        js_path = Path(base_settings.BASE_DIR) / "static" / "js" / "public.js"
        js_text = js_path.read_text(encoding="utf-8")
        assert "startShowcaseVideo" in js_text
        assert "source[data-src]" in js_text
        assert "setTimeout(startShowcaseVideo" not in js_text
        assert "requestIdleCallback(startShowcaseVideo" not in js_text
        assert "pointerdown" in js_text

    def test_public_hero_pages_preload_lcp_and_unblock_detail_paint(self, client):
        logo_path = Path(base_settings.BASE_DIR) / "static" / "images" / "fieldops-logo.webp"
        assert logo_path.stat().st_size < 60_000

        for path, asset in [
            ("/", "fieldops-workflow-visual.webp"),
            ("/features/", "workflow-field-operations.webp"),
            ("/about/", "about_hero.webp"),
            ("/resources/", "resources_hero.webp"),
        ]:
            resp = client.get(path)
            assert resp.status_code == 200
            html = resp.content.decode("utf-8")
            assert 'rel="preload" as="image"' in html
            assert asset in html
            assert 'fetchpriority="high"' in html

        detail_tpl = (Path(base_settings.BASE_DIR) / "templates" / "public" / "detail.html").read_text(
            encoding="utf-8"
        )
        assert '<h1 class="fx-detail-title">' in detail_tpl
        assert '<div class="fx-detail-image-card" data-hero-interactive-image>' in detail_tpl
        assert 'fetchpriority="high"' in detail_tpl


class TestAssetHierarchyTightQueryBudget:
    def test_hierarchy_hub_query_count_tight(self, client, org_a, site_a1, make_category, make_asset, owner_a):
        cat = make_category(org_a, "Turbines")
        roots = []
        for idx in range(4):
            root = make_asset(org_a, site_a1, f"H-ROOT-{idx}", category=cat)
            for j in range(3):
                child = make_asset(org_a, site_a1, f"H-COMP-{idx}-{j}", category=cat)
                asset_hierarchy.add_component(parent=root, child=child, actor=owner_a)
            roots.append(root)

        client.force_login(owner_a)
        client.get(f"/app/assets/hierarchy/?root={roots[0].pk}")  # warm session & caches

        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(f"/app/assets/hierarchy/?root={roots[0].pk}")
        assert resp.status_code == 200
        non_sp = [
            q for q in ctx.captured_queries
            if not q["sql"].lstrip().upper().startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
        ]
        assert len(non_sp) <= 10, f"Expected <= 10 queries on hierarchy hub, executed {len(non_sp)}"


class TestCapacityAndArgon2ConcurrencyControls:
    def test_argon2_semaphore_bounds_concurrent_native_hashing(self, monkeypatch):
        monkeypatch.setenv("ARGON2_MAX_CONCURRENT", "2")
        hasher = FieldOpsArgon2PasswordHasher()
        encoded = hasher.encode(PASSWORD, hasher.salt())

        active = 0
        peak = 0
        lock = threading.Lock()
        real_verify = Argon2PasswordHasher.verify

        def tracked_verify(self_obj, raw_pw, enc):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.03)
                return real_verify(self_obj, raw_pw, enc)
            finally:
                with lock:
                    active -= 1

        with mock.patch.object(Argon2PasswordHasher, "verify", autospec=True, side_effect=tracked_verify):
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(
                    pool.map(
                        lambda idx: hasher.verify(PASSWORD if idx % 2 == 0 else "WrongPass!", encoded),
                        range(6),
                    )
                )

        assert results == [True, False, True, False, True, False]
        assert 1 <= peak <= 2

    def test_database_from_url_pooler_and_conn_max_age_env(self, monkeypatch):
        monkeypatch.delenv("DB_CONN_MAX_AGE", raising=False)
        monkeypatch.delenv("DB_CONN_HEALTH_CHECKS", raising=False)
        monkeypatch.delenv("DB_DISABLE_PREPARED_STATEMENTS", raising=False)
        monkeypatch.delenv("DB_DISABLE_SERVER_SIDE_CURSORS", raising=False)

        session_cfg = base_settings.database_from_url("postgresql://u:p@db.example:5432/app?sslmode=require")
        assert session_cfg["CONN_MAX_AGE"] == 60
        assert session_cfg["CONN_HEALTH_CHECKS"] is False
        assert session_cfg["OPTIONS"] == {"sslmode": "require"}
        assert "DISABLE_SERVER_SIDE_CURSORS" not in session_cfg

        tx_cfg = base_settings.database_from_url("postgresql://u:p@pooler.example:6543/app")
        assert tx_cfg["OPTIONS"].get("prepare_threshold") is None
        assert tx_cfg["DISABLE_SERVER_SIDE_CURSORS"] is True

        monkeypatch.setenv("DB_CONN_MAX_AGE", "120")
        monkeypatch.setenv("DB_CONN_HEALTH_CHECKS", "true")
        custom_cfg = base_settings.database_from_url("postgresql://u:p@db.example:5432/app")
        assert custom_cfg["CONN_MAX_AGE"] == 120
        assert custom_cfg["CONN_HEALTH_CHECKS"] is True

    def test_render_start_build_children_respects_env_and_defaults(self):
        script_path = Path(base_settings.BASE_DIR).parent / "scripts" / "render_start.py"
        spec = importlib.util.spec_from_file_location("render_start", script_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        default_children = mod.build_children({"PORT": "10000"})
        web_cmd = default_children["web"]
        assert web_cmd[web_cmd.index("--workers") + 1] == "1"
        assert web_cmd[web_cmd.index("--threads") + 1] == "12"
        assert web_cmd[web_cmd.index("--bind") + 1] == "0.0.0.0:10000"

        scaled = mod.build_children({
            "PORT": "8000",
            "WEB_CONCURRENCY": "2",
            "GUNICORN_THREADS": "12",
            "GUNICORN_TIMEOUT": "90",
            "GUNICORN_GRACEFUL_TIMEOUT": "30",
            "CELERY_POOL": "threads",
            "CELERY_CONCURRENCY": "2",
        })
        assert scaled["web"][scaled["web"].index("--workers") + 1] == "2"
        assert scaled["web"][scaled["web"].index("--threads") + 1] == "12"
        assert scaled["web"][scaled["web"].index("--timeout") + 1] == "90"
        assert scaled["celery"][scaled["celery"].index("--pool") + 1] == "threads"
        assert scaled["celery"][scaled["celery"].index("--concurrency") + 1] == "2"

        safe_fallback = mod.build_children({"WEB_CONCURRENCY": "invalid", "GUNICORN_THREADS": "-3"})
        assert safe_fallback["web"][safe_fallback["web"].index("--workers") + 1] == "1"
        assert safe_fallback["web"][safe_fallback["web"].index("--threads") + 1] == "1"


class TestRequestScopedCacheAndJWTBatching:
    def test_warm_jwt_auth_me_and_dashboards_execute_zero_sql(self, org_a, owner_a):
        cache.clear()
        tok = str(RefreshToken.for_user(owner_a).access_token)
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {tok}", HTTP_X_ORGANIZATION_ID=str(org_a.pk))

        # Warm auth:user, tenancy:mems, and rbac:bundle
        assert api.get("/api/v1/auth/me/").status_code == 200
        assert api.get("/api/v1/dashboards/").status_code == 200

        with CaptureQueriesContext(connection) as ctx_me:
            r_me = api.get("/api/v1/auth/me/")
        assert r_me.status_code == 200
        assert len(r_me.data["organizations"]) == 1
        non_sp_me = [
            q for q in ctx_me.captured_queries
            if not q["sql"].lstrip().upper().startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
        ]
        assert len(non_sp_me) == 0, f"Expected 0 SQL on warm /auth/me/, got {len(non_sp_me)}"

        with CaptureQueriesContext(connection) as ctx_dash:
            r_dash = api.get("/api/v1/dashboards/")
        assert r_dash.status_code == 200
        non_sp_dash = [
            q for q in ctx_dash.captured_queries
            if not q["sql"].lstrip().upper().startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
        ]
        assert len(non_sp_dash) == 0, f"Expected 0 SQL on warm /dashboards/, got {len(non_sp_dash)}"

    def test_work_order_list_page_constants_cache_rtts_across_sites(
        self, client, org_a, site_a1, make_site, make_category, make_asset, owner_a
    ):
        cache.clear()
        cat = make_category(org_a, "Valves")
        owner_m = Membership.objects.get(organization=org_a, user=owner_a)
        for i in range(10):
            s = make_site(org_a, f"WOS-{i}", name=f"WO Site {i}")
            a = make_asset(org_a, s, f"A-WOS-{i}", category=cat)
            wo_services.create_work_order(
                org_a, site_id=s.pk, asset=a, actor=owner_a, membership=owner_m,
                title=f"Multi-site WO {i}", work_type="PREVENTIVE", priority="MEDIUM",
            )

        client.force_login(owner_a)
        sess = client.session
        sess["active_org_id"] = str(org_a.pk)
        sess.save()

        client.get("/app/work-orders/")  # warm caches

        cache_calls = {"get": 0, "get_many": 0}
        orig_get, orig_many = cache.get, cache.get_many

        @functools.wraps(orig_get)
        def wrapped_get(*a, **kw):
            cache_calls["get"] += 1
            return orig_get(*a, **kw)

        @functools.wraps(orig_many)
        def wrapped_many(*a, **kw):
            cache_calls["get_many"] += 1
            return orig_many(*a, **kw)

        with mock.patch.object(cache, "get", side_effect=wrapped_get), mock.patch.object(
            cache, "get_many", side_effect=wrapped_many
        ), CaptureQueriesContext(connection) as ctx:
            resp = client.get("/app/work-orders/")

        assert resp.status_code == 200
        non_sp = [
            q for q in ctx.captured_queries
            if not q["sql"].lstrip().upper().startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
        ]
        assert len(non_sp) <= 9, f"Expected <= 9 SQL queries on /app/work-orders/, got {len(non_sp)}"
        assert cache_calls["get_many"] <= 3, f"Expected <= 3 cache.get_many calls, got {cache_calls}"
        assert cache_calls["get"] <= 12, f"Expected <= 12 cache.get calls, got {cache_calls}"

    def test_jwt_user_deactivation_and_revocation_immediate_with_user_cache(self, org_a, owner_a, make_member):
        cache.clear()
        member = make_member(org_a, "jwt_active_inv@alpha.test", "asset_manager")
        user = member.user
        tok_obj = RefreshToken.for_user(user).access_token
        raw_tok = str(tok_obj)
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_tok}", HTTP_X_ORGANIZATION_ID=str(org_a.pk))

        assert api.get("/api/v1/assets/").status_code == 200  # warms auth:user + RBAC

        # Deactivating user invalidates auth:user immediately via post_save signal
        user.is_active = False
        user.save(update_fields=["is_active"])
        assert api.get("/api/v1/assets/").status_code == 401

        # Re-activating works again; revoking JTI / user tokens rejects immediately
        user.is_active = True
        user.save(update_fields=["is_active"])
        assert api.get("/api/v1/assets/").status_code == 200

        revoke_token_jti(str(tok_obj["jti"]))
        assert api.get("/api/v1/assets/").status_code == 401

        tok2 = str(RefreshToken.for_user(user).access_token)
        api2 = APIClient()
        api2.credentials(HTTP_AUTHORIZATION=f"Bearer {tok2}", HTTP_X_ORGANIZATION_ID=str(org_a.pk))
        assert api2.get("/api/v1/assets/").status_code == 200
        time.sleep(0.02)
        revoke_user_tokens(user.pk)
        assert api2.get("/api/v1/assets/").status_code == 401

        # Request-scoped RBAC clears immediately when role changes mid-request
        from apps.rbac import cache as rbac_cache

        req_tok = rbac_cache.begin_request_cache()
        try:
            custom_role = rbac.create_role(
                org_a, name="MidReq Role", description="Temp", permission_codes=["asset.view"], actor=owner_a
            )
            rbac.set_membership_assignments(member, [(custom_role, None)], actor=owner_a)
            assert rbac.has_permission(member, "asset.view") is True
            rbac.update_role(
                custom_role, name=custom_role.name, description="", permission_codes=["work_order.view"], actor=owner_a
            )
            assert rbac.has_permission(member, "asset.view") is False
        finally:
            rbac_cache.end_request_cache(req_tok)

        # Updating only last_login preserves cached version
        invalidate_user_auth_cache(user.pk)
        with mock.patch("apps.accounts.signals.invalidate_user_auth_cache") as mock_inv:
            user.last_login = timezone.now()
            user.save(update_fields=["last_login"])
        mock_inv.assert_not_called()


class TestDashboardAndChecklistConsolidation:
    def test_dashboard_hub_page_consolidated_query_budget(self, client, p3, owner_a):
        cache.clear()
        client.force_login(owner_a)
        sess = client.session
        sess["active_org_id"] = str(p3["org"].pk)
        sess.save()

        client.get("/app/dashboards/")  # warm nav + RBAC caches
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get("/app/dashboards/")
        assert resp.status_code == 200
        non_sp = [
            q for q in ctx.captured_queries
            if not q["sql"].lstrip().upper().startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
        ]
        assert len(non_sp) <= 16, f"Expected <= 16 SQL queries on /app/dashboards/, got {len(non_sp)}"

    def test_work_order_snapshot_and_checklist_adapter_skip_empty_templates(self, p3):
        org = p3["org"]
        site = p3["site"]
        now = timezone.now()
        end_dt = now + datetime.timedelta(days=1)
        start_dt = now - datetime.timedelta(days=30)

        with CaptureQueriesContext(connection) as ctx_snap:
            snap = dashboard_metrics.compute_work_order_snapshots(org, [site])
        assert isinstance(snap["open_count"], int)
        assert isinstance(snap["overdue_count"], int)
        assert len(ctx_snap) == 1

        with CaptureQueriesContext(connection) as ctx_sla:
            sla = dashboard_metrics.compute_sla_compliance(org, [site], start_dt, end_dt)
        assert "overall_compliance" in sla
        assert len(ctx_sla) == 1

        wo = _prepare_in_progress_wo(p3, title="Checklist Empty Template WO")
        wo.checklist_status = "PENDING"
        wo.checklist_validation_state = "PENDING"
        wo.save(update_fields=["checklist_status", "checklist_validation_state"])

        from apps.workorders.checklist_adapter import get_checklist_summaries

        ChecklistTemplate.objects.for_organization(org).delete()
        with CaptureQueriesContext(connection) as ctx_chk:
            summaries = get_checklist_summaries(org, [wo])
        assert wo.pk in summaries
        assert len(ctx_chk) == 1, f"Expected 1 query when no ChecklistTemplates exist, got {len(ctx_chk)}"


def _non_sp_queries(ctx) -> list[dict]:
    return [
        q for q in ctx.captured_queries
        if not q["sql"].lstrip().upper().startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
    ]


class TestApiReadCache:
    @staticmethod
    def _client_for(user, org) -> APIClient:
        tok = str(RefreshToken.for_user(user).access_token)
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {tok}", HTTP_X_ORGANIZATION_ID=str(org.pk))
        return c

    @override_settings(READ_CACHE_ENABLED=True)
    def test_api_read_cache_hits_and_invalidates_across_mutations(self, p3, owner_a):
        from apps.audit import services as audit_services
        from apps.core import read_cache
        from apps.incidents.models import ServiceRequest
        from apps.sites.models import Site
        from apps.workorders.models import WorkOrder

        cache.clear()
        org = p3["org"]
        wo = _prepare_in_progress_wo(p3, title="Initial Cache Title")
        ServiceRequest.objects.create(
            organization=org,
            number="SR-RC-001",
            site=p3["site"],
            asset=p3["asset"],
            title="SR Cache Check",
            reported_by=p3["ops"],
            occurred_at=timezone.now(),
        )
        c = self._client_for(owner_a, org)

        # Warm auth/RBAC + read caches across endpoints
        for url in (
            "/api/v1/work-orders/",
            "/api/v1/incidents/",
            "/api/v1/sites/",
            "/api/v1/dashboards/operations/",
            "/api/v1/audit-logs/",
        ):
            assert c.get(url).status_code == 200

        # Warm hits execute zero non-savepoint SQL queries and return exact JSON
        for url in ("/api/v1/work-orders/", "/api/v1/incidents/", "/api/v1/sites/", "/api/v1/dashboards/operations/"):
            with CaptureQueriesContext(connection) as ctx:
                resp = c.get(url)
            assert resp.status_code == 200
            assert len(_non_sp_queries(ctx)) == 0, f"Expected 0 SQL on cached {url}, got {len(_non_sp_queries(ctx))}"
            assert isinstance(resp.json(), dict)

        # AuditLog write must NOT evict business caches, MUST invalidate audit endpoint
        audit_services.record(
            "work_order.viewed_check", actor=owner_a, organization=org, target=wo, target_repr=wo.order_number
        )
        with CaptureQueriesContext(connection) as ctx_biz:
            r_wo_after_audit = c.get("/api/v1/work-orders/")
        assert r_wo_after_audit.status_code == 200
        assert len(_non_sp_queries(ctx_biz)) == 0

        r_audit_after = c.get("/api/v1/audit-logs/")
        assert r_audit_after.status_code == 200
        assert any(row["action"] == "work_order.viewed_check" for row in r_audit_after.json()["results"])

        # 1. Model .save() invalidates business cache immediately
        wo.title = "Saved Title v2"
        wo.save(update_fields=["title", "updated_at"])
        titles = [row["title"] for row in c.get("/api/v1/work-orders/").json()["results"]]
        assert "Saved Title v2" in titles

        # 2. TenantQuerySet.update() invalidates business cache immediately
        WorkOrder.objects.for_organization(org).filter(pk=wo.pk).update(title="Bulk QuerySet Title v3")
        titles = [row["title"] for row in c.get("/api/v1/work-orders/").json()["results"]]
        assert "Bulk QuerySet Title v3" in titles

        # 3. TenantQuerySet.bulk_create() & bulk_update() invalidate immediately
        s_bulk = Site(organization=org, name="Bulk Site 99", code="BLK-99")
        created_sites = Site.objects.bulk_create([s_bulk])
        site_codes = [row["code"] for row in c.get("/api/v1/sites/").json()["results"]]
        assert "BLK-99" in site_codes

        created_sites[0].name = "Bulk Site Updated"
        Site.objects.bulk_update(created_sites, ["name"])
        site_names = [row["name"] for row in c.get("/api/v1/sites/").json()["results"]]
        assert "Bulk Site Updated" in site_names

        # 4. .delete() invalidates immediately
        created_sites[0].delete()
        site_codes_after_del = [row["code"] for row in c.get("/api/v1/sites/").json()["results"]]
        assert "BLK-99" not in site_codes_after_del

        # 5. last_login-only save must NOT bump global user version; real User save DOES
        assert c.get("/api/v1/sites/").status_code == 200
        with mock.patch.object(read_cache, "bump_global_user_version") as mock_u_bump:
            owner_a.last_login = timezone.now()
            owner_a.save(update_fields=["last_login"])
        mock_u_bump.assert_not_called()

        with mock.patch.object(read_cache, "bump_global_user_version") as mock_u_bump2:
            owner_a.full_name = "Updated Owner Display"
            owner_a.save(update_fields=["full_name"])
        mock_u_bump2.assert_called_once()

    @override_settings(READ_CACHE_ENABLED=True)
    def test_api_read_cache_tenant_member_rbac_isolation_and_exclusions(
        self, org_a, org_b, owner_a, owner_b, site_a1, site_a2, site_b1, make_scoped_member, make_portal_client, p3
    ):
        from apps.workorders.models import WorkOrder

        cache.clear()
        wo_a1 = _prepare_in_progress_wo(p3, title="Site A1 Work")
        wo_a2 = wo_services.create_work_order(
            org_a, site=site_a2, asset=p3["asset2"], title="Site A2 Work", actor=owner_a
        )
        _ = (wo_a1, wo_a2)

        c_owner_a = self._client_for(owner_a, org_a)
        c_owner_b = self._client_for(owner_b, org_b)
        scoped_tech = make_scoped_member(org_a, "scoped.tech@alpha.test", "technician", [site_a1])
        c_scoped = self._client_for(scoped_tech.user, org_a)
        portal_user, _portal_mem, _portal_acc = make_portal_client(org_a, email="portal.rc@acme.test")
        c_portal = self._client_for(portal_user, org_a)

        # Warm owner_a cache first
        r_oa_sites = c_owner_a.get("/api/v1/sites/")
        assert r_oa_sites.status_code == 200
        assert {s["code"] for s in r_oa_sites.json()["results"]} >= {"A1", "A2"}

        # Cross-tenant isolation: owner_b sees only Org B sites
        r_ob_sites = c_owner_b.get("/api/v1/sites/")
        assert r_ob_sites.status_code == 200
        ob_codes = {s["code"] for s in r_ob_sites.json()["results"]}
        assert "B1" in ob_codes and "A1" not in ob_codes and "A2" not in ob_codes

        # Same-tenant per-membership scoping: site-restricted tech sees ONLY site A1
        r_sc_sites = c_scoped.get("/api/v1/sites/")
        assert r_sc_sites.status_code == 200
        sc_codes = {s["code"] for s in r_sc_sites.json()["results"]}
        assert "A1" in sc_codes and "A2" not in sc_codes

        # Client persona exclusion: 403 enforced BEFORE cache lookup even though owner_a warmed /work-orders/
        assert c_owner_a.get("/api/v1/work-orders/").status_code == 200
        assert c_portal.get("/api/v1/work-orders/").status_code == 403

        # Live RBAC revocation overrides previously warmed cache (returns 403 immediately)
        custom_role = rbac.create_role(
            org_a, name="Temp Viewer", description="RC test", permission_codes=["site.view"], actor=owner_a
        )
        m_temp = Membership.objects.filter(organization=org_a, user=scoped_tech.user).first()
        rbac.set_membership_assignments(m_temp, [(custom_role, None)], actor=owner_a)
        assert c_scoped.get("/api/v1/sites/").status_code == 200  # warm with role
        rbac.update_role(
            custom_role, name=custom_role.name, description="RC revoked", permission_codes=["asset.view"], actor=owner_a
        )
        assert c_scoped.get("/api/v1/sites/").status_code == 403

        # Exclusions: export returns CSV (not JSON cached) and missing UUID 404 is not cached
        exp1 = c_owner_a.get("/api/v1/audit-logs/export/")
        exp2 = c_owner_a.get("/api/v1/audit-logs/export/")
        assert exp1.status_code == 200 and "text/csv" in exp1["Content-Type"]
        assert exp2.status_code == 200 and not getattr(exp2, "_read_cache_hit", False)

        missing_id = uuid.uuid4()
        assert c_owner_a.get(f"/api/v1/work-orders/{missing_id}/").status_code == 404
        WorkOrder.objects.filter(pk=wo_a1.pk).update(title="Post 404 still works")
        assert c_owner_a.get(f"/api/v1/work-orders/{wo_a1.pk}/").status_code == 200

    @override_settings(READ_CACHE_ENABLED=True)
    def test_dashboard_metrics_and_checklist_adapter_cache_invalidation(self, p3, owner_a):
        from apps.workorders.checklist_adapter import get_checklist_summaries

        cache.clear()
        org = p3["org"]
        site = p3["site"]
        now = timezone.now()
        start_dt = now - datetime.timedelta(days=30)
        end_dt = now + datetime.timedelta(days=1)

        d1 = dashboard_metrics.get_operations_dashboard(org, [site], start_dt, end_dt)
        with CaptureQueriesContext(connection) as ctx_d2:
            d2 = dashboard_metrics.get_operations_dashboard(org, [site], start_dt, end_dt)
        assert d2 == d1
        assert len(_non_sp_queries(ctx_d2)) == 0

        wo = _prepare_in_progress_wo(p3, title="Dashboard Invalidate WO")
        wo.checklist_status = "PENDING"
        wo.checklist_validation_state = "PENDING"
        wo.save(update_fields=["checklist_status", "checklist_validation_state"])

        d3 = dashboard_metrics.get_operations_dashboard(org, [site], start_dt, end_dt)
        assert d3["kpis"]["open_work_orders"] >= d1["kpis"]["open_work_orders"] + 1

        # Checklist template cache hit & invalidation on template change
        tpl = ChecklistTemplate.objects.create(
            organization=org,
            key=uuid.uuid4(),
            version=1,
            name="RC Required Check",
            status=TEMPLATE_ACTIVE,
            is_required=True,
            work_type="CORRECTIVE",
            created_by=owner_a,
        )
        s1 = get_checklist_summaries(org, [wo])
        with CaptureQueriesContext(connection) as ctx_chk:
            s2 = get_checklist_summaries(org, [wo])
        assert s2[wo.pk] == s1[wo.pk]
        tpl_sql = [q for q in _non_sp_queries(ctx_chk) if 'from "checklists_checklisttemplate"' in q["sql"].lower()]
        assert len(tpl_sql) == 0

        tpl.is_required = False
        tpl.save(update_fields=["is_required", "updated_at"])
        with CaptureQueriesContext(connection) as ctx_chk_after:
            s3 = get_checklist_summaries(org, [wo])
        tpl_sql_after = [
            q for q in _non_sp_queries(ctx_chk_after)
            if 'from "checklists_checklisttemplate"' in q["sql"].lower()
        ]
        assert len(tpl_sql_after) == 1
        assert wo.pk in s3
