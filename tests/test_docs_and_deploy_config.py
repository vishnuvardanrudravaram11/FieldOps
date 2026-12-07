from pathlib import Path

from django.conf import settings

REPO_ROOT = Path(settings.BASE_DIR).parent


def test_keepalive_workflow_uses_active_render_health_url():
    keepalive = (REPO_ROOT / ".github" / "workflows" / "keepalive.yml").read_text(encoding="utf-8")
    assert "fieldops-nexus-web.onrender.com" not in keepalive
    assert "fieldops-vpd-nb4u.onrender.com" not in keepalive
    assert "https://fieldops-4rja.onrender.com/health/live/" in keepalive


def test_deployment_and_source_docs_have_no_dead_file_references():
    deployment = (REPO_ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    source_of_truth = (REPO_ROOT / "docs" / "PROJECT_SOURCE_OF_TRUTH.md").read_text(encoding="utf-8")

    assert "fieldops-nexus-web.onrender.com" not in deployment
    assert "fieldops-vpd-nb4u.onrender.com" not in deployment
    assert "https://fieldops-4rja.onrender.com" in deployment
    for dead_ref in (
        "scripts/smoke_stack.py",
        "PHASE_0_MANUAL_TEST.md",
        "MODULE_STATUS.md",
        "TRACEABILITY.md",
        "PROJECT_MAP.md",
    ):
        assert dead_ref not in deployment, f"Dead reference '{dead_ref}' in docs/DEPLOYMENT.md"
        assert dead_ref not in source_of_truth, f"Dead reference '{dead_ref}' in docs/PROJECT_SOURCE_OF_TRUTH.md"

    assert (REPO_ROOT / "docs" / "REQUIREMENTS_TRACEABILITY_MATRIX.md").exists()
    assert (REPO_ROOT / "docs" / "ARCHITECTURE.md").exists()
