import inspect
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework_simplejwt.tokens import RefreshToken

from apps.core.exceptions import DomainError
from apps.files import services as files
from apps.portal.models import PortalAccount
from apps.rbac import services as rbac
from apps.rbac.models import Role
from apps.sites.models import Site
from apps.tenancy.models import Membership
from apps.ui import utils as ui_utils
from apps.workorders.models import WorkOrder

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7\x9a\xa0\xa0\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.mark.django_db
def test_workspace_drawer_escapes_domain_error_message(client, org_a, owner_a):
    site = Site.objects.create(organization=org_a, name="Plant Escape", code="PE-01", status=Site.Status.ACTIVE)
    wo = WorkOrder.objects.create(
        organization=org_a,
        site=site,
        order_number="WO-XSS-001",
        title="Inspect Relay",
        work_type="CORRECTIVE",
        status="ASSIGNED",
    )
    client.force_login(owner_a)
    payload = "<script>alert('xss')</script>"
    with patch("apps.workspace.services.get_drawer_summary", side_effect=DomainError(payload)):
        resp = client.get(reverse("workspace:drawer", args=[wo.pk]))

    assert resp.status_code == 403
    body = resp.content.decode("utf-8")
    assert payload not in body
    assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in body


@pytest.mark.django_db
def test_files_download_rejects_query_param_jwt_allows_bearer_header(client, org_a, owner_a, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    role_a = Role.objects.unscoped().filter(organization=org_a).first()
    att = files.attach(SimpleUploadedFile("doc.png", PNG), target=role_a, organization=org_a, user=owner_a)
    token = str(RefreshToken.for_user(owner_a).access_token)
    download_url = reverse("files:download", args=[att.pk])

    # Query-string ?token= must NOT authenticate downloads (leaks JWTs in logs/Referrer/history)
    query_resp = client.get(f"{download_url}?token={token}")
    assert query_resp.status_code in (302, 401, 403)

    # Authorization: Bearer header remains supported
    bearer_resp = client.get(download_url, HTTP_AUTHORIZATION=f"Bearer {token}")
    assert bearer_resp.status_code == 200
    list(bearer_resp.streaming_content)


@pytest.mark.django_db
def test_runtime_helpers_contain_no_mock_introspection(org_a, owner_a, make_member):
    for mod in (ui_utils, rbac):
        src = inspect.getsource(mod)
        assert "unittest.mock" not in src
        assert "is_client_mock" not in src
        assert "is_owner_mock" not in src
        assert '"_is_client"' not in src
        assert '"_is_owner"' not in src

    owner_membership = Membership.objects.get(organization=org_a, user=owner_a)
    tech_membership = make_member(org_a, "tech-nomock@alpha.test", "technician")
    client_membership = make_member(org_a, "client-nomock@alpha.test", "client_requester")
    PortalAccount.objects.create(organization=org_a, membership=client_membership, company_name="Client Co")

    assert rbac.is_owner(owner_membership) is True
    assert rbac.is_owner(tech_membership) is False
    assert ui_utils.is_client_membership(owner_membership) is False
    assert ui_utils.is_client_membership(client_membership) is True
