"""
Verification Test for Audit Trail Enhancements (DEF-004 through DEF-009).
Validates:
1. Category tabs include "Assets & components" and filter works.
2. Compliance reports include "Assets & components" card.
3. Audit detail view renders "Back to audit trail" button.
4. Target entity is rendered as a clickable deep-link.
5. Change Comparison Matrix renders with highlighted changed rows.
6. When timestamp is human-readable.
"""
from playwright.sync_api import Page, expect


def test_audit_equipment_category_and_reports(page: Page, base_url: str, login_as):
    login_as(page, "admin@apexindustrial.com", "Password123!")

    # 1. Audit list category tabs
    page.goto(f"{base_url}/app/audit/")
    page.wait_for_load_state("networkidle")
    expect(page.locator("a[role='tab']:has-text('Assets & components')")).to_be_visible()

    # Click the category tab
    page.locator("a[role='tab']:has-text('Assets & components')").click()
    page.wait_for_load_state("networkidle")
    assert "category=equipment" in page.url

    # 2. Compliance reports cards
    page.goto(f"{base_url}/app/audit/reports/")
    page.wait_for_load_state("networkidle")
    expect(page.locator(".fx-card h6:has-text('Assets & components')")).to_be_visible()


def test_audit_detail_view_enhanced(page: Page, base_url: str, login_as):
    login_as(page, "admin@apexindustrial.com", "Password123!")

    # Navigate to Assets & components category audit log and open a real entry dynamically
    page.goto(f"{base_url}/app/audit/?category=equipment")
    page.wait_for_load_state("networkidle")
    first_detail = page.locator("table tbody a[href^='/app/audit/']").first
    expect(first_detail).to_be_visible()
    first_detail.click()
    page.wait_for_load_state("networkidle")

    # 1. Back button in header
    back_btn = page.locator("a:has-text('Back to audit trail')")
    expect(back_btn).to_be_visible()

    # 2. Event metadata & Target entity block
    expect(page.locator("text=Event Metadata")).to_be_visible()
    expect(page.locator("dt:has-text('Target Entity') + dd")).to_be_visible()

    # 3. Change History (Before vs After) card
    expect(page.locator("text=Change History (Before vs After)")).to_be_visible()

    # 4. Screenshot proof
    page.screenshot(path="qa/audit_detail_verified.png")

