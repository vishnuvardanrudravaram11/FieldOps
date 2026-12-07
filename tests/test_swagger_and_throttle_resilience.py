"""Tests verifying Swagger docs and schema resilience under cache outages."""
from unittest.mock import patch

from django.test import Client, RequestFactory
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from apps.core.throttling import SafeAnonRateThrottle, SafeUserRateThrottle


def test_swagger_and_schema_views_resilient_to_cache_outage():
    """Verify /api/v1/docs/ and /api/v1/schema/ succeed with throttle_classes=[]."""
    rf = RequestFactory()
    req_docs = rf.get("/api/v1/docs/", HTTP_HOST="localhost")
    req_schema = rf.get("/api/v1/schema/", HTTP_HOST="localhost")

    # With throttle_classes=[], views succeed even if default cache would error
    docs_view = SpectacularSwaggerView.as_view(url_name="schema", throttle_classes=[])
    docs_resp = docs_view(req_docs)
    assert docs_resp.status_code == 200

    schema_view = SpectacularAPIView.as_view(throttle_classes=[])
    schema_resp = schema_view(req_schema)
    assert schema_resp.status_code == 200


def test_safe_throttles_fallback_to_locmem():
    """Verify SafeAnonRateThrottle and SafeUserRateThrottle gracefully fall back under cache failure."""
    rf = RequestFactory()
    request = rf.get("/api/v1/assets/", HTTP_HOST="localhost")

    anon_throttle = SafeAnonRateThrottle()
    with patch.object(anon_throttle.cache, "get", side_effect=Exception("Redis connection down")):
        allowed = anon_throttle.allow_request(request, None)
        assert allowed is True

    user_throttle = SafeUserRateThrottle()
    with patch.object(user_throttle.cache, "get", side_effect=Exception("Redis connection down")):
        allowed = user_throttle.allow_request(request, None)
        assert allowed is True


def test_client_get_docs_and_schema():
    """End-to-end client request to /api/v1/docs/ and schema redirect."""
    client = Client()
    resp = client.get("/api/v1/docs/")
    assert resp.status_code == 200
    assert b"swagger" in resp.content.lower()

    # Verify swagger redirect alias
    resp_redirect = client.get("/docs/")
    assert resp_redirect.status_code == 302
    assert resp_redirect["Location"] == "/api/v1/docs/"


def test_schema_endpoint_caches_per_format_and_survives_cache_outage():
    """Verify /api/v1/schema/ caches YAML and JSON separately and handles cache failures cleanly."""
    from django.core.cache import cache
    from drf_spectacular.generators import SchemaGenerator

    from apps.core.api_views import clear_cached_schema

    clear_cached_schema()
    cache.clear()
    client = Client()
    stub_schema = {"openapi": "3.0.3", "paths": {"/api/v1/members/": {}}}

    try:
        with patch.object(SchemaGenerator, "get_schema", return_value=stub_schema) as mock_gen:
            yaml_first = client.get("/api/v1/schema/")
            yaml_second = client.get("/api/v1/schema/")
            json_first = client.get("/api/v1/schema/", HTTP_ACCEPT="application/json")
            json_second = client.get("/api/v1/schema/", HTTP_ACCEPT="application/json")

            assert yaml_first.status_code == 200 and yaml_second.status_code == 200
            assert "application/vnd.oai.openapi" in yaml_first["Content-Type"]
            assert "application/json" in json_first["Content-Type"]
            assert json_first.json()["paths"] == {"/api/v1/members/": {}}
            assert json_second.json()["paths"] == {"/api/v1/members/": {}}
            assert "Accept" in yaml_first["Vary"]
            assert mock_gen.call_count == 2  # Once for YAML, once for JSON; repeats served from cache

        clear_cached_schema()
        cache.clear()
        with (
            patch("apps.core.api_views.cache.get", side_effect=Exception("Redis connection down")),
            patch("apps.core.api_views.cache.set", side_effect=Exception("Redis connection down")),
        ):
            resp_outage = client.get("/api/v1/schema/")
            assert resp_outage.status_code == 200
            assert b"/api/v1/members/" in resp_outage.content
    finally:
        clear_cached_schema()
        cache.clear()
