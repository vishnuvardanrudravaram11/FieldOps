from pathlib import Path

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from apps.tenancy import services as tenancy_services
from apps.ui.forms import normalize_phone_input, validate_phone_number

pytestmark = pytest.mark.django_db


def test_postel_phone_normalization_accepts_messy_formats():
    """Postel's law: harmless phone formatting noise normalizes cleanly before validation."""
    assert normalize_phone_input("tel:+91\u00a0 98765  43210") == "+91 98765 43210"
    assert validate_phone_number("tel: +91 98765 43210") == "+91 98765 43210"
    assert validate_phone_number("555.012.3456") == "555-012-3456"
    assert validate_phone_number("+1\u00a0(555)\u2013012\u20143456") == "+1 (555)-012-3456"

    with pytest.raises(ValidationError):
        validate_phone_number("123456")
    with pytest.raises(ValidationError):
        validate_phone_number("tel:call#9876543210")


def test_platform_org_delete_now_renders_poka_yoke_and_feedforward(client, platform_admin, org_a):
    """Poka-yoke & Feedforward: permanent org delete requires typing org name and names destructive CTA."""
    tenancy_services.schedule_organization_deletion(
        org_a,
        days=7,
        reason="End of contract verification",
        actor=platform_admin,
    )
    client.force_login(platform_admin)
    resp = client.get(reverse("platform_admin:organizations"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")

    assert 'id="fx-confirm-type-wrap"' in html
    assert 'id="fx-confirm-type-input"' in html
    assert f'data-confirm-type="{org_a.name}"' in html
    assert 'data-confirm-title="Permanently Delete Organization"' in html
    assert 'data-confirm-ok-label="Permanently Delete"' in html


def test_static_ux_assets_contain_expected_guards():
    """Verify static CSS/JS carry 300ms loader delay, goal-gradient start, snap, fling, and reduced-motion."""
    root = Path(__file__).resolve().parent.parent
    app_css = (root / "src/static/css/app.css").read_text(encoding="utf-8")
    wo_css = (root / "src/static/css/workorder.css").read_text(encoding="utf-8")
    app_js = (root / "src/static/js/app.js").read_text(encoding="utf-8")
    public_js = (root / "src/static/js/public.js").read_text(encoding="utf-8")

    assert "@keyframes fxLoaderGoalStart" in app_css
    assert ".htmx-request .fx-global-loader" not in app_css
    assert "@media (prefers-reduced-motion: reduce)" in app_css
    assert "@media (prefers-reduced-motion: reduce)" in wo_css

    assert "window.fxNormalizePhoneInput" in app_js
    assert "autofillFromIndiaPin" in app_js
    assert "300" in app_js
    assert ".offcanvas-end.show" in app_js

    assert "Math.round(projectedPos / step)" in public_js
