import re
import subprocess
from datetime import date, timedelta
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.contrib.staticfiles.storage import staticfiles_storage
from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.audit import selectors as audit_selectors
from apps.audit import services as audit_services
from apps.contracts import exports as contract_exports
from apps.contracts import selectors as contract_selectors
from apps.contracts import services as contract_services
from apps.incidents import services as incident_services
from apps.portal import services as portal_services
from apps.portal.models import PortalAccount, PortalAssetGrant
from apps.sla import selectors as sla_selectors
from apps.sla.models import SLABreach, SLAProfile, SLATracking
from apps.tenancy.models import Membership
from apps.workorders.models import WorkOrder, WorkOrderEvent
from config.settings import base as base_settings

pytestmark = pytest.mark.django_db
User = get_user_model()


def _sql_count(ctx: CaptureQueriesContext) -> int:
    return sum(
        1
        for q in ctx.captured_queries
        if not q["sql"].lstrip().upper().startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
    )


def test_audit_dashboard_metrics_and_reports_consolidated_queries(org_a, site_a1, owner_a, as_user):
    """PERF-005: get_audit_dashboard_metrics and /api/v1/audit-logs/reports/ must avoid loop counts."""
    owner_m = Membership.objects.get(organization=org_a, user=owner_a)
    for action in (
        "auth.login",
        "work_order.status_changed",
        "asset.updated",
        "qr.scan_denied",
        "audit.exported",
    ):
        audit_services.record(action, actor=owner_a, organization=org_a, site_id=site_a1.pk, target_repr=action)

    # Warm any RBAC/content-type caches first.
    audit_selectors.get_audit_dashboard_metrics(owner_m, org_a)

    with CaptureQueriesContext(connection) as q_metrics:
        metrics = audit_selectors.get_audit_dashboard_metrics(owner_m, org_a)

    # Consolidated from 29 separate queries down to ~6 (or fewer) queries.
    assert _sql_count(q_metrics) <= 8
    assert metrics["total_events"] >= 5
    assert metrics["today_events"] >= 5
    assert metrics["security_events"] >= 2
    assert metrics["workflow_events"] >= 1
    assert metrics["record_modification_events"] >= 1
    assert metrics["failed_denied_events"] >= 1
    assert metrics["evidence_events"] >= 1
    assert len(metrics["daily_trend"]) == 7

    client = as_user(owner_a, org_a)
    client.get("/api/v1/audit-logs/reports/")
    with CaptureQueriesContext(connection) as q_reports:
        resp = client.get("/api/v1/audit-logs/reports/")

    assert resp.status_code == 200
    assert _sql_count(q_reports) <= 8
    reports_by_cat = {r["category"]: r["event_count"] for r in resp.json()["reports"]}
    assert reports_by_cat["security"] >= 2
    assert reports_by_cat["exports"] >= 1


def test_sla_metrics_consolidated_queries(org_a, site_a1, owner_a, make_asset, make_member):
    """PERF-009: sla_selectors.metrics and metrics_for_trackings must execute consolidated aggregates."""
    owner_m = Membership.objects.get(organization=org_a, user=owner_a)
    reporter = make_member(org_a, "sla_rep@alpha.test", "technician")
    asset = make_asset(org_a, site_a1, "SLA-OPT-1")
    asset2 = make_asset(org_a, site_a1, "SLA-OPT-2")
    sr1 = incident_services.create_request(
        org_a, asset=asset, reporter=reporter, actor=reporter.user, title="Tracking 1"
    )
    sr2 = incident_services.create_request(
        org_a, asset=asset2, reporter=reporter, actor=reporter.user, title="Tracking 2"
    )
    profile = SLAProfile.objects.create(
        organization=org_a,
        name="Standard Ops SLA",
        applies_to=SLAProfile.AppliesTo.REQUEST,
    )
    now = timezone.now()
    SLATracking.objects.create(
        organization=org_a,
        request=sr1,
        site=site_a1,
        profile=profile,
        priority="HIGH",
        response_minutes=30,
        resolution_minutes=240,
        warning_percent=80,
        started_at=now - timedelta(hours=2),
        response_due_at=now + timedelta(minutes=30),
        resolution_due_at=now + timedelta(hours=4),
        status=SLATracking.Status.ACTIVE,
        response_state=SLATracking.TargetState.PENDING,
        resolution_state=SLATracking.TargetState.PENDING,
    )
    t_breached = SLATracking.objects.create(
        organization=org_a,
        request=sr2,
        site=site_a1,
        profile=profile,
        priority="CRITICAL",
        response_minutes=15,
        resolution_minutes=120,
        warning_percent=80,
        started_at=now - timedelta(hours=3),
        response_due_at=now - timedelta(hours=2),
        resolution_due_at=now - timedelta(hours=1),
        status=SLATracking.Status.BREACHED,
        response_state=SLATracking.TargetState.BREACHED,
        resolution_state=SLATracking.TargetState.BREACHED,
    )
    SLABreach.objects.create(
        organization=org_a,
        tracking=t_breached,
        profile=profile,
        site=site_a1,
        target_kind="RESPONSE",
        priority="CRITICAL",
        breached_at=now - timedelta(hours=2),
        detected_at=now - timedelta(hours=2),
        status=SLABreach.Status.OPEN,
        escalation_level=1,
    )

    with CaptureQueriesContext(connection) as q_metrics:
        m = sla_selectors.metrics(owner_m, org_a)
    assert _sql_count(q_metrics) <= 6
    assert m["trackings"] == 2
    assert m["active"] == 1
    assert m["breached"] == 1
    assert m["breaches_total"] == 1
    assert m["breaches_open"] == 1
    assert m["breaches_escalated"] == 1
    assert m["breaches_open_by_priority"]["response"]["CRITICAL"] == 1
    assert sum(m["breach_trend"].values()) == 1

    qs = sla_selectors.trackings_for(owner_m, org_a)
    with CaptureQueriesContext(connection) as q_sub:
        sub = sla_selectors.metrics_for_trackings(qs, owner_m, org_a)
    assert _sql_count(q_sub) <= 4
    assert sub["trackings"] == 2
    assert sub["breaches_open"] == 1


def test_workorder_events_endpoint_constant_queries_no_actor_n_plus_1(
    org_a, site_a1, owner_a, make_asset, as_user
):
    """PERF-009: GET /api/v1/work-orders/{id}/events/ must select_related('actor') in O(1) queries."""
    asset = make_asset(org_a, site_a1, "WO-EVT-1")
    wo = WorkOrder.objects.create(
        organization=org_a,
        site=site_a1,
        asset=asset,
        order_number="WO-PERF-EVT-1",
        title="Event N+1 Regression",
        work_type=WorkOrder.WorkType.CORRECTIVE,
        status=WorkOrder.Status.DRAFT,
    )
    WorkOrderEvent.objects.create(
        organization=org_a,
        work_order=wo,
        actor=owner_a,
        action="created",
        to_status="DRAFT",
    )

    client = as_user(owner_a, org_a)
    assert client.get(f"/api/v1/work-orders/{wo.pk}/events/").status_code == 200

    with CaptureQueriesContext(connection) as q_one:
        r_one = client.get(f"/api/v1/work-orders/{wo.pk}/events/")
    assert r_one.status_code == 200

    for idx in range(8):
        u = User.objects.create_user(
            email=f"evt_actor_{idx}@alpha.test",
            password="Correct-Horse-Battery-9",
            full_name=f"Actor {idx}",
        )
        WorkOrderEvent.objects.create(
            organization=org_a,
            work_order=wo,
            actor=u,
            action="note",
            reason=f"Event {idx}",
        )

    with CaptureQueriesContext(connection) as q_many:
        r_many = client.get(f"/api/v1/work-orders/{wo.pk}/events/")
    assert r_many.status_code == 200
    assert len(r_many.json()) == 9
    assert _sql_count(q_many) == _sql_count(q_one)


def test_contracts_bulk_csv_export_constant_queries(org_a, site_a1, owner_a, make_asset):
    """PERF-008: Bulk contract export uses prefetched covered_assets rather than per-row count()."""
    owner_m = Membership.objects.get(organization=org_a, user=owner_a)
    provider = contract_services.create_provider(org_a, name="Atlas Motors Ltd", actor=owner_a)
    a1 = make_asset(org_a, site_a1, "CNT-EXP-1")
    contract_services.create_agreement(
        org_a,
        kind="AMC",
        reference="AMC-PERF-01",
        title="Pump Annual Maintenance 1",
        provider=provider,
        site=site_a1,
        start_date=date(2026, 1, 1),
        end_date=date(2027, 1, 1),
        assets=[a1],
        actor=owner_a,
    )

    qs = contract_selectors.agreements_for(owner_m, org_a)
    contract_exports.build_bulk_export("csv", qs, org_a, actor=owner_a)
    with CaptureQueriesContext(connection) as q_one:
        res1 = contract_exports.build_bulk_export("csv", qs, org_a, actor=owner_a)
    assert res1.rows == 1

    for idx in range(2, 6):
        asset_i = make_asset(org_a, site_a1, f"CNT-EXP-{idx}")
        contract_services.create_agreement(
            org_a,
            kind="AMC",
            reference=f"AMC-PERF-0{idx}",
            title=f"Pump Annual Maintenance {idx}",
            provider=provider,
            site=site_a1,
            start_date=date(2026, 1, 1),
            end_date=date(2027, 1, 1),
            assets=[asset_i],
            actor=owner_a,
        )

    with CaptureQueriesContext(connection) as q_many:
        res5 = contract_exports.build_bulk_export("csv", qs, org_a, actor=owner_a)
    assert res5.rows == 5
    assert _sql_count(q_many) == _sql_count(q_one)


def test_incidents_dashboard_renders_without_python_uuid_list(client, org_a, site_a1, owner_a, make_asset, make_member):
    """PERF-011: /app/incidents/dashboard/ works cleanly with Cast subquery and aggregated counts."""
    reporter = make_member(org_a, "inc_dash_rep@alpha.test", "technician")
    asset = make_asset(org_a, site_a1, "INC-DASH-1")
    sr = incident_services.create_request(
        org_a,
        asset=asset,
        reporter=reporter,
        actor=reporter.user,
        title="Dashboard Leak Test",
        severity="CRITICAL",
    )
    audit_services.record(
        "incident.noted",
        actor=owner_a,
        organization=org_a,
        site_id=site_a1.pk,
        target=sr,
        target_repr=sr.number,
    )

    client.force_login(owner_a)
    resp = client.get("/app/incidents/dashboard/")
    assert resp.status_code == 200
    assert resp.context["counts"]["open"] >= 1
    assert resp.context["counts"]["critical"] >= 1


def test_portal_auto_grant_sync_skips_writes_when_already_synced(org_a, site_a1, make_member, make_asset):
    """PERF-007: sync_portal_grants_for_account avoids savepoints and full model loads when synced."""
    asset = make_asset(org_a, site_a1, "PORTAL-SYNC-1")
    client_m = make_member(org_a, "portal_perf@alpha.test", "client_requester")
    account = PortalAccount.objects.create(
        organization=org_a,
        membership=client_m,
        is_enabled=True,
        auto_grant_assets=True,
    )
    PortalAssetGrant.objects.filter(portal_account=account, asset=asset).delete()

    created = portal_services.sync_portal_grants_for_account(account)
    assert created == 1
    assert PortalAssetGrant.objects.filter(portal_account=account).count() == 1

    with CaptureQueriesContext(connection) as q_noop:
        created_again = portal_services.sync_portal_grants_for_account(account)
    assert created_again == 0
    assert _sql_count(q_noop) <= 4
    assert not any(
        q["sql"].lstrip().upper().startswith(("SAVEPOINT ", "INSERT "))
        for q in q_noop.captured_queries
    )


def test_manifest_static_storage_and_landing_video_deferred(client):
    """PERF-010 & PERF-012: Staticfiles use Manifest storage and landing video defers loading."""
    assert (
        base_settings.STORAGES["staticfiles"]["BACKEND"]
        == "whitenoise.storage.CompressedManifestStaticFilesStorage"
    )

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert 'class="fx-showcase-video"' in html
    assert 'preload="none"' in html
    assert "poster=" in html
    assert 'preload="auto"' not in html

    video_block = html.split('class="fx-showcase-video"', 1)[1].split("</video>", 1)[0]
    assert "data-src=" in video_block
    assert ' src="' not in video_block

    js_path = Path(finders.find("js/public.js"))
    js_src = js_path.read_text(encoding="utf-8")
    assert "startShowcaseVideo" in js_src
    assert "source[data-src]" in js_src


def _collect_literal_static_refs(src_root: Path) -> set[str]:
    """Extract literal static asset paths referenced in templates, JS, and catalog data."""
    from apps.ui import public_catalog

    refs: set[str] = set()
    tpl_re = re.compile(r"\{%\s*static\s+['\"]([^'\"]+)['\"]\s*%\}")
    py_re = re.compile(r"\bstatic\(\s*['\"]([^'\"]+)['\"]\s*\)")
    url_re = re.compile(r"""['"]/static/([^'"?#]+)['"]""")

    for base_dir in (src_root / "templates", src_root / "static" / "js"):
        for path in base_dir.rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="ignore")
                refs.update(tpl_re.findall(text))
                refs.update(m for m in url_re.findall(text) if not m.endswith("/"))

    for path in (src_root / "apps").rglob("*.py"):
        refs.update(py_re.findall(path.read_text(encoding="utf-8", errors="ignore")))

    for attr in dir(public_catalog):
        obj = getattr(public_catalog, attr)
        if isinstance(obj, dict):
            for item in obj.values():
                if isinstance(item, dict) and "image_path" in item:
                    refs.add(item["image_path"])
    return refs


def test_manifest_static_assets_resolve_and_render(client, tmp_path):
    """All referenced static assets must exist in the production manifest and be tracked in Git."""
    src_root = Path(base_settings.BASE_DIR)
    repo_root = src_root.parent
    refs = _collect_literal_static_refs(src_root)
    assert refs

    with override_settings(STATIC_ROOT=str(tmp_path), STORAGES=base_settings.STORAGES):
        call_command("collectstatic", interactive=False, clear=True, verbosity=0)

        missing_manifest = []
        for ref in sorted(refs):
            try:
                staticfiles_storage.url(ref)
            except ValueError as exc:
                missing_manifest.append((ref, str(exc)))
        assert not missing_manifest, f"Missing staticfiles manifest entries: {missing_manifest}"

        resp_home = client.get("/")
        assert resp_home.status_code == 200
        resp_missing = client.get("/favicon.ico")
        assert resp_missing.status_code == 404

    if (repo_root / ".git").exists():
        tracked = {
            line.removeprefix("src/static/")
            for line in subprocess.check_output(
                ["git", "ls-files", "src/static"], cwd=repo_root, text=True
            ).splitlines()
        }
        untracked = sorted(
            ref for ref in refs if (src_root / "static" / ref).exists() and ref not in tracked
        )
        assert not untracked, f"Static assets exist locally but are not tracked in Git: {untracked}"
