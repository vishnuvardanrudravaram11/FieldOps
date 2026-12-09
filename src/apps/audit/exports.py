"""Audit evidence exports (CSV / XLSX / PDF). They read the SAME queryset the viewer shows (organization + site
scope + filters), cap at ``EXPORT_LIMIT`` rows (newest first; the file says when it is truncated) and are themselves
audited (``audit.exported``). Spreadsheet cells that could be interpreted as formulas are neutralised."""
from __future__ import annotations

import csv
import datetime
import io
import json
from dataclasses import dataclass

from django.utils import timezone

EXPORT_LIMIT = 10000
FORMATS = {"csv": ("text/csv; charset=utf-8", "csv"),
           "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
           "pdf": ("application/pdf", "pdf"),
           "zip": ("application/zip", "zip")}
COLUMNS = ["When (UTC)", "Actor", "Action", "Entity type", "Entity id", "Entity", "Site", "Before", "After",
           "Details", "IP address", "Request id"]


@dataclass
class Export:
    body: bytes
    content_type: str
    filename: str
    rows: int
    truncated: bool


def _safe(value) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _json(value) -> str:
    return "" if (value is None or value == {} or value == []) else json.dumps(
        value, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False
    )


def rows_for(qs, org):
    """[(columns...)] for the newest ``EXPORT_LIMIT`` rows, plus the truncated flag."""
    from apps.sites.models import Site

    sites = {s.pk: s.code for s in Site.objects.for_organization(org)}
    items = list(
        qs.select_related(None)
        .order_by("-occurred_at", "-id")
        .values_list(
            "occurred_at",
            "actor_email",
            "action",
            "target_type",
            "target_id",
            "target_repr",
            "site_id",
            "before",
            "after",
            "metadata",
            "ip_address",
            "request_id",
        )[: EXPORT_LIMIT + 1]
    )
    truncated = len(items) > EXPORT_LIMIT
    out = []
    for (
        occurred_at,
        actor_email,
        action_name,
        target_type,
        target_id,
        target_repr,
        site_id,
        before,
        after,
        metadata,
        ip_address,
        request_id,
    ) in items[:EXPORT_LIMIT]:
        out.append([
            occurred_at.astimezone(datetime.UTC).strftime("%Y-%m-%d %H:%M:%S"),
            actor_email or "system",
            action_name,
            target_type,
            target_id,
            target_repr,
            sites.get(site_id, "") if site_id else "",
            _json(before),
            _json(after),
            _json(metadata),
            ip_address or "",
            request_id,
        ])
    return out, truncated


def build(fmt: str, qs, org, *, actor, filters_text: str = "") -> Export:
    if fmt not in FORMATS:
        raise ValueError("Unknown export format.")
    rows, truncated = rows_for(qs, org)
    stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
    ctype, ext = FORMATS[fmt]
    name = f"audit-{org.slug}-{stamp}.{ext}"
    note = f"Showing the newest {EXPORT_LIMIT} rows only; narrow the filters to export the rest." if truncated else ""
    meta = [f"Organization: {org.name}", f"Generated: {timezone.now().strftime('%Y-%m-%d %H:%M:%S')} UTC by "
            f"{getattr(actor, 'email', '')}", f"Rows: {len(rows)}", f"Filters: {filters_text or 'none'}"]
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(COLUMNS)
        for r in rows:
            w.writerow([_safe(c) for c in r])
        body = ("﻿" + buf.getvalue()).encode("utf-8")
    elif fmt == "xlsx":
        body = _xlsx(rows, meta, note)
    elif fmt == "zip":
        body = _zip(rows, meta, note, org)
    else:
        body = _pdf(rows, meta, note)
    return Export(body, ctype, name, len(rows), truncated)


def _zip(rows, meta, note, org) -> bytes:
    import hashlib
    import zipfile

    buf_csv = io.StringIO()
    w = csv.writer(buf_csv)
    w.writerow(COLUMNS)
    for r in rows:
        w.writerow([_safe(c) for c in r])
    csv_bytes = ("﻿" + buf_csv.getvalue()).encode("utf-8")

    json_records = [dict(zip(COLUMNS, r, strict=False)) for r in rows]
    json_bytes = json.dumps(json_records, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False).encode("utf-8")

    meta_doc = {
        "organization": org.name,
        "organization_slug": org.slug,
        "exported_at": timezone.now().isoformat(),
        "total_rows": len(rows),
        "note": note,
        "meta": meta,
        "checksums": {
            "audit_trail.csv": hashlib.sha256(csv_bytes).hexdigest(),
            "audit_trail.json": hashlib.sha256(json_bytes).hexdigest(),
        },
    }
    manifest_bytes = json.dumps(meta_doc, indent=2, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")

    readme_content = f"""FieldOps Nexus - Audit Trail Evidentiary Archive
==================================================
Organization : {org.name} ({org.slug})
Exported At  : {timezone.now().strftime('%Y-%m-%d %H:%M:%S')} UTC
Total Events : {len(rows)}
Security     : Append-only PostgreSQL trigger protection (audit_immutable_trigger)

Files Included:
1. audit_trail.csv  - Tabular CSV export of all filtered audit events.
2. audit_trail.json - Structured JSON format including state diffs and context.
3. manifest.json    - Digital evidence manifest with SHA-256 cryptographic hashes.

Integrity Verification:
To verify that these audit logs have not been tampered with:
- Windows (PowerShell):
    Get-FileHash audit_trail.csv, audit_trail.json -Algorithm SHA256
- Linux / macOS (Terminal):
    sha256sum audit_trail.csv audit_trail.json
Compare the resulting hashes against the values recorded in manifest.json.
""".encode()

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.txt", readme_content)
        zf.writestr("audit_trail.csv", csv_bytes)
        zf.writestr("audit_trail.json", json_bytes)
        zf.writestr("manifest.json", manifest_bytes)
    return out.getvalue()


def _xlsx(rows, meta, note) -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Audit")
    for i, width in enumerate((20, 28, 28, 24, 38, 40, 8, 40, 40, 40, 16, 34), start=1):
        ws.column_dimensions[chr(64 + i)].width = width
    ws.freeze_panes = "A2"

    bold = Font(bold=True)
    header_cells = []
    for col in COLUMNS:
        cell = WriteOnlyCell(ws, value=col)
        cell.font = bold
        header_cells.append(cell)
    ws.append(header_cells)

    for r in rows:
        ws.append([_safe(c) for c in r])

    info = wb.create_sheet("About")
    for line in meta + ([note] if note else []):
        info.append([line])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _pdf(rows, meta, note) -> bytes:
    import textwrap

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=24, rightMargin=24, topMargin=24, bottomMargin=24,
                            title="Audit evidence")
    story = [Paragraph("Audit evidence", styles["Title"])]
    story += [Paragraph(line.replace("&", "&amp;").replace("<", "&lt;"), styles["Normal"]) for line in meta]
    if note:
        story.append(Paragraph(f"<b>{note}</b>", styles["Normal"]))
    story.append(Spacer(1, 8))

    def cell(text, max_len=90, wrap_at=30):
        s = str(text or "")
        if len(s) > max_len:
            s = s[: max_len - 1] + "…"
        if len(s) > wrap_at:
            return textwrap.fill(s, width=wrap_at, break_long_words=True, break_on_hyphens=False)
        return s

    header = ["When (UTC)", "Actor", "Action", "Entity", "Site", "Change"]
    style = TableStyle([
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("LEADING", (0, 0), (-1, -1), 8.5),
        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
    ])
    col_widths = [78, 120, 110, 190, 36, 280]
    formatted = [
        [cell(r[0], 20, 20), cell(r[1], 40, 26), cell(r[2], 40, 24), cell(f"{r[3]} {r[5]}", 70, 42),
         cell(r[6], 10, 10), cell(r[8] or r[9], 110, 62)]
        for r in rows
    ]
    chunk_size = 250
    if not formatted:
        t = Table([header], repeatRows=1, colWidths=col_widths)
        t.setStyle(style)
        story.append(t)
    else:
        for i in range(0, len(formatted), chunk_size):
            t = Table([header] + formatted[i : i + chunk_size], repeatRows=1, colWidths=col_widths)
            t.setStyle(style)
            story.append(t)
    doc.build(story)
    return out.getvalue()
