"""Regression tests for sub-second API optimization workstreams:

1. Query budgets and O(1) member/inspection scaling across high-cost endpoints.
2. Short-TTL versioned RBAC/membership cache invalidation & cross-tenant fail-closed security.
3. OWASP 2023 Argon2id password hasher configuration and transparent PBKDF2 migration.
"""
from __future__ import annotations

import datetime
import uuid

import pytest
from axes.models import AccessAttempt, AccessLog
from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.hashers import FieldOpsArgon2PasswordHasher
from apps.accounts.models import User
from apps.checklists.models import ChecklistItem, ChecklistTemplate, Finding, Inspection, InspectionResponse
from apps.checklists.workflow import ACTIVE as TEMPLATE_ACTIVE
from apps.checklists.workflow import COMPLETED as INSPECTION_COMPLETED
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
