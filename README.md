# FieldOps Nexus — Enterprise Asset, Maintenance & Field Service ERP
## Hardened Release Build (`HPE-PRD-2026-FOPS02`)

[![Build & CI](https://img.shields.io/badge/ruff-0%20errors-brightgreen)](#)
[![Security Audit](https://img.shields.io/badge/pip--audit-0%20CVEs-brightgreen)](#)
[![Python Version](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue)](https://www.python.org/)
[![Django Version](https://img.shields.io/badge/django-5.2.19%20LTS-green)](https://www.djangoproject.com/)
[![PostgreSQL](https://img.shields.io/badge/postgresql-16%20relational-blue)](https://www.postgresql.org/)

---

## 1. Project Overview

**FieldOps Nexus** is a multi-tenant enterprise ERP platform engineered for **VPD Technologies** to manage distributed facilities, multi-tier physical equipment hierarchies, preventive maintenance recurrence, incident response, field technician dispatch, inventory parts lifecycle, customer sign-off, and compliance auditability.

### Architecture & Hardening Highlights
* **Zero Mock Persistence**: 76 first-party relational models backed by PostgreSQL (`114` Django migration files across `src/apps/*`).
* **Fail-Closed Multi-Tenancy**: Organization-scoped ORM managers, `TenantContextMiddleware`, and strict cross-tenant `404`/`403` isolation.
* **Fine-Grained RBAC**: 11 site-scoped enterprise role templates plus least-privilege permission gates on HTML and REST views.
* **Security Controls**: `django-axes` HTTP 429 login throttling, JWT JTI/user revocation, delivery-time SSRF & HTTP redirect protection on webhook outbox delivery, auto-escaped HTML breadcrumbs, psycopg SQL identifier quoting, clean dependency lockfile (`0` CVEs via `pip-audit`), and Content Security Policy middleware.
* **Immutable Audit Trail**: Append-only `audit_auditlog` secured by PostgreSQL row triggers (`UPDATE`/`DELETE` blocked) and least-privilege DB role separation scripts (`scripts/harden_db_roles.py`).
* **OpenAPI 3.0.3 Contract**: `386` documented API paths, `522` operations, `349` component schemas (`0` OpenAPI validation errors).

---

## 2. Integrated Enterprise Modules (M01 – M15)

1. **M01 — Site & Location Master**: Multi-tier facilities, zones, service areas, operating calendars, and contact hierarchies.
2. **M02 — Asset Registry & Hierarchy**: Equipment tree parent-child relations, technical specifications, health rollups, and lifecycle states.
3. **M03 — Asset Identification**: Non-enumerable UUIDs, QR/barcode generation, label printing, and meter logging.
4. **M04 — Preventive Maintenance**: Time-based and meter-based recurrence engines, automated work order generation, and concurrency locks.
5. **M05 — Incidents & Service Requests**: Client/internal intake, duplicate detection, downtime tracking, triage pipeline, and work order conversion.
6. **M06 — Work Orders & Dispatch**: Complete state machine (`DRAFT` -> `PLANNED` -> `ASSIGNED` -> `DISPATCHED` -> `IN_PROGRESS` -> `ON_HOLD` -> `COMPLETED` -> `SUPERVISOR_REVIEW` -> `CLOSED` / `CANCELLED`), scheduling, and closure approval.
7. **M07 — Technician Workspace**: Mobile-responsive execution sheet, travel logging, labor recording, parts consumption, completion evidence, and digital sign-off.
8. **M08 — Checklists & Safety Inspections**: Dynamic inspection templates, scoring, photo verification, and mandatory completion gates.
9. **M09 — Inventory & Parts Requisitions**: Stock catalog, warehouse bins, stock reservations, parts issuance/returns, and double-entry ledger movements.
10. **M10 — Contracts & Coverage**: Vendor master (`ServiceProvider`), coverage agreements, exclusion rules, and export generators (CSV/XLSX/PDF).
11. **M11 — Service Level Agreements (SLA)**: Priority-based response/resolution timers, hold/pause tracking, and automated escalations.
12. **M12 — Notifications**: In-app notification center and asynchronous Celery email/webhook integration outbox.
13. **M13 — Client Service Portal**: Dedicated portal dashboard, restricted asset visibility, service request tracking, and closure confirmation.
14. **M14 — Operational Dashboards**: Real-time KPI aggregation, technician utilization, MTTR/MTBF calculations, and immutable report snapshots.
15. **M15 — Immutable Compliance Ledger**: Tamper-proof audit trail capturing actor, timestamp, IP, before/after diffs, and SHA-256 export archives.

---

## 3. Quickstart & Local Setup

### Option A: Docker Compose (Recommended)
```bash
python scripts/bootstrap_env.py                      # Generates .env with secure random keys
docker compose up -d --build                         # Starts web, db (PG 16), redis, worker, beat, nginx
docker compose exec web python manage.py migrate     # Applies all 114 migrations
docker compose exec -e FIELDOPS_ALLOW_DEMO_SEED=true web python manage.py seed_dev_demo
```
Access the application at `http://localhost:8080/`.

### Option B: Local Python `.venv` + PostgreSQL
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.lock
pip install pytest pytest-django pytest-cov ruff

# Launch PostgreSQL 16 container
docker run -d --name fieldops-pg -e POSTGRES_USER=fieldops -e POSTGRES_PASSWORD=fieldops -e POSTGRES_DB=fieldops -p 5432:5432 postgres:16-alpine

$env:DJANGO_SETTINGS_MODULE = 'config.settings.dev'
$env:DJANGO_SECRET_KEY = 'dev-secret-key-change-in-production'
$env:DATABASE_URL = 'postgres://fieldops:fieldops@localhost:5432/fieldops'
$env:PYTHONPATH = 'src'

python manage.py migrate
python manage.py seed_dev_demo
python manage.py runserver 8000
```

---

## 4. Demo User Accounts

All local seed accounts share the default development password: **`FieldOps-Dev-2026!`**

| Login Email | Enterprise Role Persona | Scope & Visibility |
|---|---|---|
| `platform@fieldops.local` | Platform Super Admin | Global cross-organization administration |
| `owner@demo.local` | Organization Owner | Full tenant access across all sites and modules |
| `admin@demo.local` | Organization Admin | User management, RBAC, inventory, and facility config |
| `planner@demo.local` | Maintenance Planner | Work order planning, PM scheduling, and dispatch |
| `supervisor@demo.local` | Maintenance Supervisor | Work order review, closure approval, and site operations |
| `technician@demo.local` | Field Service Technician | Assigned work orders, travel log, parts consumption, workspace |
| `requester@demo.local` | Client Requester | Client Service Portal (`/portal/`), service request tracking |

---

## 5. Verification, Quality & Load Benchmarking

```powershell
# Static lint, migration drift, deploy checks & OpenAPI contract
ruff check src tests manage.py
python manage.py makemigrations --check --dry-run
python manage.py check --deploy --fail-level ERROR
python manage.py spectacular --validate --file /dev/null

# Security & dependency audit
pip-audit -r requirements.lock
bandit -r src -q -ll

# Full automated suite + app-embedded tests
$env:DJANGO_SETTINGS_MODULE = 'config.settings.test'
$env:TEST_DATABASE_URL = 'postgres://fieldops:fieldops@127.0.0.1:5432/fieldops'
pytest tests/ --cov=src/apps --cov-report=term-missing
pytest src/apps/assets/tests.py src/apps/sla/tests.py src/apps/workspace/tests.py

# Concurrent HTTP load benchmark (k6)
k6 run scripts/k6_load_test.js
```

**Latest Verified Baseline (PostgreSQL 16 + Python 3.12.8):**
- **Test Suite (`tests/`):** `1,678` passed, `1` failed (`tests/test_db_role_hardening.py::test_postgres_truncate_privilege_removal_verified` requires PostgreSQL `CREATEROLE` on the test DB role; passes under CI superuser). **79% statement coverage** across `31,681` statements in `src/apps`.
- **App-Embedded Suites (`src/apps/{assets,sla,workspace}/tests.py`):** `36` passed, `0` failed.
- **Playwright Browser E2E Suite (`tests/qa_playwright/`):** `105` passed, `0` failed against live PostgreSQL + `config.settings.prod` local HTTP server.
- **Static & Security Checks:** `ruff` = `0` errors; `pip-audit` = `0` vulnerabilities; `bandit` = `0` High findings (`2` informational Medium findings on static SQL constants in historical migration `0003_fix_snapshot_schema.py`); OpenAPI schema = `0` errors across `386` paths / `522` operations.
- **Load Benchmark (`scripts/k6_load_test.js`, 20 VUs, 25s, single-process Windows HTTP server):** With `CONN_MAX_AGE=60`, `DEBUG=False`, and load-test throttling disabled, achieved **47.05 req/s**, **0.00% HTTP errors** (`1,276/1,276` checks passed), `172.20 ms` median latency, `440.97 ms` p90, and `556.69 ms` p95 (`17–37 ms` warm single-request API latency); with DRF `600/min` user throttling enabled under `dev`, hit expected `48` HTTP 429 throttle responses out of 757 calls.

---

## 6. Reference Documentation

* [Release Changelog](docs/CHANGELOG.md)
* [Requirements Traceability Matrix](docs/REQUIREMENTS_TRACEABILITY_MATRIX.md)
* [Architecture Guide](docs/ARCHITECTURE.md)
* [Auth & RBAC Foundation](docs/AUTH_RBAC_FOUNDATION.md)
* [Domain Model](docs/DOMAIN_MODEL.md)
* [Deployment & Production Hardening](docs/DEPLOYMENT.md)
* [Architectural Decisions Log](docs/DECISIONS.md)
* [Master Business Workflow](docs/FIELDOPS_NEXUS_MASTER_BUSINESS_WORKFLOW.md)
