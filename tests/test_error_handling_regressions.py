"""Regression tests for missing-import NameError exception handlers and duplicate definitions."""
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.assets.models import Asset, AssetCategory
from apps.incidents.dashboard_views import ROLE_TITLES
from apps.inventory.models import Part
from apps.rbac import services as rbac
from apps.rbac.models import Permission, RolePermission
from apps.workorders.forms import LaborForm
from apps.workorders.models import WorkOrder

pytestmark = pytest.mark.django_db


def test_document_upload_catches_django_validation_error_without_name_error(client, org_a, site_a1, owner_a):
    cat = AssetCategory.objects.create(organization=org_a, name="Upload Err Cat")
    asset = Asset.objects.create(
        organization=org_a,
        site=site_a1,
        category=cat,
        asset_tag="UPL-ERR-01",
        name="Upload Err Asset",
    )
    client.force_login(owner_a)
    pdf = SimpleUploadedFile("spec.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF", content_type="application/pdf")

    with patch("apps.assets.views.services.add_document", side_effect=ValidationError("Corrupt PDF structure.")):
        resp = client.post(
            f"/app/assets/{asset.pk}/documents/",
            data={"title": "Test Spec", "doc_type": "PDF", "file": pdf},
            follow=True,
        )

    assert resp.status_code == 200
    assert "Corrupt PDF structure." in resp.content.decode()


def _grant_inventory_request(org, role_key):
    role = rbac.system_role_by_key(org, role_key)
    perm, _ = Permission.objects.get_or_create(
        code="inventory.request", defaults={"module": "M09", "description": "Request parts"}
    )
    RolePermission.objects.get_or_create(role=role, permission=perm)
    return role


def test_work_order_part_api_rejects_supervisor_with_403_not_500(as_user, org_a, site_a1, make_member, owner_a):
    _grant_inventory_request(org_a, "supervisor")
    sup_m = make_member(org_a, "sup.part.err@alpha.test", "supervisor")
    cat = AssetCategory.objects.create(organization=org_a, name="API Part Cat")
    asset = Asset.objects.create(
        organization=org_a, site=site_a1, category=cat, asset_tag="PRT-ERR-1", name="Asset 1"
    )
    wo = WorkOrder.objects.create(
        organization=org_a,
        site=site_a1,
        asset=asset,
        order_number="WO-ERR-001",
        title="Part Error Test",
        created_by=owner_a,
    )
    part = Part.objects.create(organization=org_a, part_number="SP-ERR-01", name="Seal Kit")

    api = as_user(sup_m.user, org_a)
    resp = api.post(
        "/api/v1/work-order-parts/",
        data={"work_order": str(wo.pk), "part": str(part.pk), "quantity": "1.000"},
        format="json",
    )
    assert resp.status_code == 403


def test_part_request_ui_view_rejects_stores_manager_with_403_not_500(client, org_a, site_a1, make_member, owner_a):
    _grant_inventory_request(org_a, "stores_manager")
    stores_m = make_member(org_a, "stores.part.err@alpha.test", "stores_manager")
    cat = AssetCategory.objects.create(organization=org_a, name="UI Part Cat")
    asset = Asset.objects.create(
        organization=org_a, site=site_a1, category=cat, asset_tag="PRT-ERR-2", name="Asset 2"
    )
    wo = WorkOrder.objects.create(
        organization=org_a,
        site=site_a1,
        asset=asset,
        order_number="WO-ERR-002",
        title="Part UI Error Test",
        created_by=owner_a,
    )
    part = Part.objects.create(organization=org_a, part_number="SP-ERR-02", name="Gasket Kit")

    client.force_login(stores_m.user)
    resp = client.post(
        f"/app/work-orders/{wo.pk}/parts/request/",
        data={"part": str(part.pk), "quantity": "2", "notes": "Urgent replacement"},
    )
    assert resp.status_code == 403


def test_dashboard_role_titles_and_labor_form_description():
    assert ROLE_TITLES["service_dispatcher"] == "Service Dispatcher"
    assert ROLE_TITLES["operations_manager"] == "Operations Manager"

    bad_form = LaborForm(
        data={
            "description": "123456",
            "hours": Decimal("1.50"),
        }
    )
    assert not bad_form.is_valid()
    assert "description" in bad_form.errors
