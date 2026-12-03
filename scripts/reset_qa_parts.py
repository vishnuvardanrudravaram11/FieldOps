import os
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
env_path = root / ".env"
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())

# Ensure src is on python path
sys.path.insert(0, str(root / "src"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

import django
django.setup()

from decimal import Decimal
from apps.workorders.models import WorkOrder, WorkOrderMaterial
from apps.inventory.models import Part, Warehouse, WorkOrderPart, StockBalance
from apps.inventory import services as inv_services
from apps.tenancy.models import Membership

def reset_test_parts():
    import json
    from apps.assets.models import Asset
    from apps.sites.models import Site
    from apps.workorders import services as wo_services

    tech = Membership.objects.get(user__email="lead.technician@apexindustrial.com")
    org = tech.organization
    owner = Membership.objects.filter(organization=org, user__email="admin@apexindustrial.com").first() or tech

    wo = WorkOrder.objects.filter(organization=org, assigned_to=tech).order_by("created_at").first()
    if wo is None:
        site = Site.objects.filter(organization=org).first()
        asset = Asset.objects.filter(organization=org).first()
        wo = wo_services.create_work_order(
            org,
            site=site,
            asset=asset,
            title="QA Parts Consumption Verification",
            description="Automated QA parts consumption verification work order.",
            work_type=WorkOrder.WorkType.CORRECTIVE,
            priority=WorkOrder.Priority.HIGH,
            actor=owner.user,
            assigned_to=tech,
        )
    if wo.status != WorkOrder.Status.IN_PROGRESS:
        WorkOrder.objects.filter(pk=wo.pk).update(status=WorkOrder.Status.IN_PROGRESS)
        wo.refresh_from_db()

    wh, _ = Warehouse.objects.get_or_create(
        organization=org,
        site=wo.site,
        defaults={"code": "WH-CMB-MAIN", "name": "Colombo Site Warehouse", "is_active": True},
    )
    part, _ = Part.objects.get_or_create(
        organization=org,
        part_number="PUMP-SEAL-20",
        defaults={"name": "Mechanical Pump Seal Kit", "unit": "EA", "min_stock": Decimal("2"), "max_stock": Decimal("50")},
    )

    # Ensure warehouse stock
    sb = StockBalance.objects.filter(warehouse=wh, part=part).first()
    if not sb or sb.on_hand < 10:
        inv_services.receive(wh, part, "20.000", actor=owner.user, reference="QA-RESET", reason="Stock for QA test")

    line = WorkOrderPart.objects.filter(work_order=wo, part=part).first()
    if not line:
        line = inv_services.request_part(wo, part, "5.000", actor=owner.user, membership=owner)

    # Clean existing material records
    WorkOrderMaterial.objects.filter(work_order=wo, part_line=line).delete()

    line.quantity_requested = Decimal("5.000")
    line.quantity_issued = Decimal("0.000")
    line.quantity_consumed = Decimal("0.000")
    line.quantity_returned = Decimal("0.000")
    line.status = WorkOrderPart.Status.REQUESTED
    line.save()

    # Reserve and issue 5 units
    inv_services.reserve(line, wh, Decimal("5.000"), actor=owner.user)
    inv_services.issue(line, wh, Decimal("5.000"), actor=owner.user)
    line.refresh_from_db()
    print(json.dumps({
        "work_order_pk": str(wo.pk),
        "order_number": wo.order_number,
        "part_number": part.part_number,
        "part_line_pk": str(line.pk),
    }))

if __name__ == "__main__":
    reset_test_parts()
