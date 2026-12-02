"""Regression tests for stored XSS, webhook delivery SSRF/redirect hardening, and SQL identifier quoting."""
import io
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from apps.assets.models import Asset, AssetCategory, AssetComponent
from apps.core.models import IntegrationEvent, WebhookEndpoint
from apps.core.outbox import dispatch_webhooks
from apps.tenancy import services as tenancy_services
from apps.tenancy.models import Membership, Organization
from apps.ui.templatetags.ui_tags import hierarchy_trail

pytestmark = pytest.mark.django_db


def test_hierarchy_trail_escapes_xss_in_asset_tags(org_a, site_a1):
    cat = AssetCategory.objects.create(organization=org_a, name="Security Test Cat")
    parent = Asset.objects.create(
        organization=org_a,
        site=site_a1,
        category=cat,
        asset_tag="<script>alert('parent')</script>",
        name="Parent Asset",
    )
    child = Asset.objects.create(
        organization=org_a,
        site=site_a1,
        category=cat,
        asset_tag='"><img src=x onerror=alert(1)>',
        name="Child Asset",
    )
    AssetComponent.objects.create(organization=org_a, parent=parent, child=child)

    rendered = str(hierarchy_trail(child))
    assert "<script>" not in rendered
    assert "<img " not in rendered
    assert "&lt;script&gt;alert(&#x27;parent&#x27;)&lt;/script&gt;" in rendered
    assert "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;" in rendered


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:8080/hook",
        "http://localhost/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:127.0.0.1]/hook",
        "http://2130706433/hook",
        "http://10.0.0.1/internal",
        "http://metadata.internal/hook",
        "file:///etc/passwd",
    ],
)
def test_dispatch_webhooks_blocks_ssrf_targets_at_delivery_time(org_a, bad_url):
    WebhookEndpoint.objects.create(
        organization=org_a,
        name="Malicious Hook",
        target_url=bad_url,
        secret_token="sec",
        event_pattern="work_order.*",
        is_active=True,
    )
    event = IntegrationEvent.objects.create(
        organization=org_a,
        event_type="work_order.completed",
        aggregate_type="work_order",
        aggregate_id="WO-SEC-1",
        payload={"ok": True},
    )
    with patch("apps.core.outbox._send_webhook_request") as mock_send:
        with pytest.raises(ValueError):
            dispatch_webhooks(event)
        assert not mock_send.called


def test_dispatch_webhooks_blocks_dns_rebinding_to_private_ip(org_a):
    WebhookEndpoint.objects.create(
        organization=org_a,
        name="DNS Rebind Hook",
        target_url="https://rebound.example.com/events",
        secret_token="sec",
        event_pattern="work_order.*",
        is_active=True,
    )
    event = IntegrationEvent.objects.create(
        organization=org_a,
        event_type="work_order.completed",
        aggregate_type="work_order",
        aggregate_id="WO-SEC-2",
        payload={"ok": True},
    )
    fake_addrinfo = [(2, 1, 6, "", ("169.254.169.254", 0))]
    with patch("apps.core.net.socket.getaddrinfo", return_value=fake_addrinfo):
        with patch("apps.core.outbox._send_webhook_request") as mock_send:
            with pytest.raises(ValueError, match="loopback, private, or cloud metadata"):
                dispatch_webhooks(event)
            assert not mock_send.called


def test_webhook_opener_blocks_http_redirects():
    from apps.core.outbox import _build_webhook_opener

    opener = _build_webhook_opener()
    # Ensure only HTTP/HTTPS handlers + our redirect handler exist (no file:// or ftp://)
    handler_schemes = set(opener.handle_open.keys())
    assert "http" in handler_schemes and "https" in handler_schemes
    assert "file" not in handler_schemes
    assert "ftp" not in handler_schemes

    # Simulate an HTTP 302 redirect to an internal cloud metadata endpoint
    req = MagicMock(full_url="https://hooks.example.com/events", type="https", headers={})
    redirect_handler = next(
        h for h in opener.handlers if isinstance(h, Exception.__class__) is False and hasattr(h, "redirect_request")
    )
    with pytest.raises(urllib.error.HTTPError):
        redirect_handler.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "http://169.254.169.254/latest")


def test_permanently_delete_organization_quotes_table_identifiers(platform_admin, owner_a):
    org = Organization.objects.create(
        name="Purge Quoting Org",
        slug="purge-quoting-org",
        status=Organization.Status.ACTIVE,
    )
    Membership.objects.create(organization=org, user=owner_a, status=Membership.Status.ACTIVE)

    tenancy_services.schedule_organization_deletion(org, days=1, reason="Security purge test", actor=platform_admin)
    ok, msg = tenancy_services.permanently_delete_organization(org, actor=platform_admin)
    assert ok is True
    assert not Organization.objects.filter(pk=org.pk).exists()
