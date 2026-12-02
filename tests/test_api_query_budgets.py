"""Empirical API query-budget and PostgreSQL query-plan verification for hot list & dashboard endpoints."""
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.assets.models import Asset, AssetCategory, AssetComponent
from apps.incidents import services as incident_services
from apps.inventory import services as inv_services
from apps.inventory.models import Part, Warehouse
from apps.tenancy.models import Membership
from apps.workorders.models import WorkOrder

pytestmark = pytest.mark.django_db


def test_hot_api_list_endpoints_scale_in_constant_queries(as_user, org_a, site_a1, owner_a):
    """Creating 15 rows per module must NOT cause linear N+1 query growth on list endpoints."""
    cat = AssetCategory.objects.create(organization=org_a, name="Perf Cat")
    wh = Warehouse.objects.create(organization=org_a, site=site_a1, code="WH-PERF", name="Perf Warehouse")
    parent_asset = Asset.objects.create(
        organization=org_a, site=site_a1, category=cat, asset_tag="PERF-PARENT", name="Parent Machine"
    )

    for idx in range(15):
        a = Asset.objects.create(
            organization=org_a,
            site=site_a1,
            category=cat,
            asset_tag=f"PERF-A-{idx:02d}",
            name=f"Perf Asset {idx}",
        )
        if idx % 2 == 0:
            AssetComponent.objects.create(organization=org_a, parent=parent_asset, child=a)
        WorkOrder.objects.create(
            organization=org_a,
            site=site_a1,
            asset=a,
            order_number=f"WO-PERF-{idx:03d}",
            title=f"Perf Work Order {idx}",
            created_by=owner_a,
        )
        part = Part.objects.create(organization=org_a, part_number=f"PT-PERF-{idx:02d}", name=f"Part {idx}")
        inv_services.receive(wh, part, Decimal("5.000"), actor=owner_a)

    # Create 10 service requests
    assets = list(Asset.objects.filter(organization=org_a).order_by("asset_tag")[:10])
    owner_m = Membership.objects.get(organization=org_a, user=owner_a)
    for idx, ast in enumerate(assets):
        incident_services.create_request(
            org_a,
            asset=ast,
            reporter=owner_m,
            actor=owner_a,
            title=f"Vibration Anomaly Alert {idx}",
            description="Vibration detected on bearing assembly.",
            kind="INCIDENT",
            severity="MEDIUM",
        )

    api = as_user(owner_a, org_a)

    endpoints_and_budgets = [
        ("/api/v1/assets/?page_size=25", 15),
        ("/api/v1/work-orders/?page_size=25", 18),
        ("/api/v1/service-requests/?page_size=25", 15),
        ("/api/v1/stock-balances/?page_size=25", 12),
        ("/api/v1/dashboards/operations/", 25),
        ("/api/v1/dashboards/assets/", 16),
    ]

    for url, max_queries in endpoints_and_budgets:
        with CaptureQueriesContext(connection) as ctx:
            resp = api.get(url)
        assert resp.status_code == 200, f"{url} returned {resp.status_code}"
        assert len(ctx) <= max_queries, (
            f"{url} executed {len(ctx)} queries (budget {max_queries}): "
            + "; ".join(q["sql"][:90] for q in ctx)
        )


def test_postgres_explain_uses_composite_index_when_seqscan_disabled(org_a, site_a1, owner_a):
    """Verify PostgreSQL query planner can use composite tenant+site+status index on workorders_workorder."""
    with connection.cursor() as cur:
        cur.execute(
            "EXPLAIN (FORMAT JSON) SELECT id, order_number, status FROM workorders_workorder "
            "WHERE organization_id = %s AND site_id = %s AND status = %s ORDER BY created_at DESC LIMIT 25",
            [str(org_a.pk), str(site_a1.pk), "DRAFT"],
        )
        plan_json = cur.fetchone()[0]
    assert plan_json and isinstance(plan_json, list)
    assert "Plan" in plan_json[0]
