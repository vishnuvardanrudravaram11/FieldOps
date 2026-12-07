"""Regression tests for Bug-005:
CSRF verification failed (403 Forbidden) error thrown on standard credential submission and redirection.
"""
import re

import pytest
from django.test import Client

from apps.accounts.models import User

pytestmark = pytest.mark.django_db


def test_bug_005_login_with_csrf_enforcement_and_logged_out_redirect():
    """Verify that visiting /accounts/login/?logged_out=1&next=... with enforce_csrf_checks=True

    and submitting credentials succeeds without 403 Forbidden CSRF failure.
    """
    User.objects.create_user(email="storesorInventory@nexus.test", password="SecurePassword@123")

    client = Client(enforce_csrf_checks=True)

    # 1. User arrives at login page after logout / redirect with query parameters
    url = "/accounts/login/?logged_out=1&next=/app/work-orders/"
    get_resp = client.get(url, HTTP_HOST="fieldops-qry5.onrender.com")
    assert get_resp.status_code == 200

    html = get_resp.content.decode()

    # 2. Extract CSRF token from rendered HTML form
    match = re.search(r'name=["\']csrfmiddlewaretoken["\']\s+value=["\']([^"\']+)["\']', html)
    assert match is not None, "CSRF token input not found in login form"
    csrf_token = match.group(1)

    # 3. Verify csrftoken cookie is present
    assert "csrftoken" in client.cookies
    assert client.cookies["csrftoken"].value

    # 4. Submit login credentials with query parameters in form action and Referer from render domain
    post_resp = client.post(
        url,
        {
            "username": "storesorInventory@nexus.test",
            "password": "SecurePassword@123",
            "csrfmiddlewaretoken": csrf_token,
            "next": "/app/work-orders/",
        },
        HTTP_HOST="fieldops-qry5.onrender.com",
        HTTP_REFERER="https://fieldops-qry5.onrender.com/accounts/login/?logged_out=1&next=/app/work-orders/",
        HTTP_ORIGIN="https://fieldops-qry5.onrender.com",
    )

    # Must succeed (302 redirect), NOT throw 403 Forbidden CSRF verification failed
    assert post_resp.status_code == 302, f"Expected 302 redirect on login, got {post_resp.status_code}"
    assert post_resp.url == "/app/work-orders/"


@pytest.mark.parametrize(
    "host",
    ["fieldops-vpd-nb4u.onrender.com", "fieldops-4rja.onrender.com"],
)
def test_bug_005_login_with_staging_origin_onrender(host):
    """Verify CSRF verification succeeds for .onrender.com deployment hosts."""
    User.objects.create_user(email=f"staging.{host.split('.')[0]}@nexus.test", password="SecurePassword@123")

    client = Client(enforce_csrf_checks=True)

    url = "/accounts/login/"
    get_resp = client.get(url, HTTP_HOST=host)
    assert get_resp.status_code == 200

    html = get_resp.content.decode()
    match = re.search(r'name=["\']csrfmiddlewaretoken["\']\s+value=["\']([^"\']+)["\']', html)
    assert match is not None
    csrf_token = match.group(1)

    post_resp = client.post(
        url,
        {
            "username": f"staging.{host.split('.')[0]}@nexus.test",
            "password": "SecurePassword@123",
            "csrfmiddlewaretoken": csrf_token,
            "next": "/app/",
        },
        HTTP_HOST=host,
        HTTP_REFERER=f"https://{host}/accounts/login/",
        HTTP_ORIGIN=f"https://{host}",
    )

    assert post_resp.status_code == 302, f"Expected 302 redirect on login, got {post_resp.status_code}"
