import re
from pathlib import Path

from django.conf import settings
from django.template import Engine

from apps.ui.templatetags.ui_tags import _ICONS

TEMPLATES_DIR = Path(settings.BASE_DIR) / "templates"
BI_ICON_TAG_RE = re.compile(r"""<i\b[^>]*\bclass=["'][^"']*\bbi\b[^"']*["'][^>]*>""", re.IGNORECASE)
ICON_TAG_CALL_RE = re.compile(r"\{%\s*icon\s+['\"]([a-zA-Z0-9_-]+)['\"]")


def test_no_missing_bootstrap_icon_font_tags_in_templates():
    offenders = []
    for html_path in sorted(TEMPLATES_DIR.rglob("*.html")):
        text = html_path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if BI_ICON_TAG_RE.search(line):
                rel = html_path.relative_to(TEMPLATES_DIR).as_posix()
                offenders.append(f"{rel}:{lineno}: {line.strip()}")

    assert offenders == [], "Found <i class='bi ...'> tags without loaded icon font:\n" + "\n".join(offenders)


def test_all_template_icon_names_exist_in_svg_registry():
    missing = []
    for html_path in sorted(TEMPLATES_DIR.rglob("*.html")):
        text = html_path.read_text(encoding="utf-8")
        for match in ICON_TAG_CALL_RE.finditer(text):
            name = match.group(1)
            if name not in _ICONS:
                rel = html_path.relative_to(TEMPLATES_DIR).as_posix()
                missing.append(f"{rel}: unknown icon '{name}'")

    assert missing == [], "Found {% icon %} references missing from ui_tags._ICONS:\n" + "\n".join(missing)


def test_updated_templates_compile_cleanly():
    engine = Engine.get_default()
    for rel in (
        "incidents/create.html",
        "sla/_tabs.html",
        "sla/profiles.html",
        "sla/profile_detail.html",
        "sla/profile_form.html",
        "sla/trackings.html",
        "sla/tracking_detail.html",
        "tenancy/platform_audit.html",
        "tenancy/platform_organizations.html",
        "tenancy/platform_organization_create.html",
    ):
        engine.get_template(rel)
