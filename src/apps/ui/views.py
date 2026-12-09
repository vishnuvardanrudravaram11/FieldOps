from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.audit.models import AuditLog
from apps.rbac import services as rbac
from apps.rbac.models import Role
from apps.tenancy import selectors
from apps.tenancy.models import Membership

from .forms import ClientOnboardingForm, DashboardFilterForm
from .pagination import paginate_dashboard_queryset
from .public_catalog import DETAIL_PAGES, get_catalog_item
from .utils import is_client_membership

PRD_MODULES = [
    {"id": "FON-M01", "slug": "organization-management", "name": "Organization & Location Master", "category": "Master Data", "app": "apps.sites", "desc": "Multi-site facility hierarchy: Organization, Site, Building, Floor, Zone, and Room mappings."},
    {"id": "FON-M02", "slug": "asset-management", "name": "Asset Management", "category": "Asset Lifecycle", "app": "apps.assets", "desc": "Master asset records, categorization, documentation, telemetry readings, and depreciation."},
    {"id": "FON-M03", "slug": "asset-hierarchy", "name": "Asset Hierarchy", "category": "Asset Lifecycle", "app": "apps.assets", "desc": "Parent-child equipment relationships, lineage trees, and component swaps."},
    {"id": "FON-M04", "slug": "maintenance-management", "name": "Maintenance Management", "category": "Maintenance", "app": "apps.maintenance", "desc": "Time and meter-based recurrence schedules, seasonal blackouts, and auto work-order creation."},
    {"id": "FON-M05", "slug": "service-management", "name": "Service Management", "category": "Service Ops", "app": "apps.incidents", "desc": "Emergency breakdowns, service request triage, priority assignment, and work-order conversion."},
    {"id": "FON-M06", "slug": "work-order-management", "name": "Work Order Management", "category": "Execution", "app": "apps.workorders", "desc": "Comprehensive job lifecycle states: draft, planned, assigned, in-progress, hold, and closure."},
    {"id": "FON-M07", "slug": "technician-workspace", "name": "Technician Workspace", "category": "Execution", "app": "apps.workspace", "desc": "Field mobility interface for checklist execution, labor timesheets, parts usage, and photo evidence."},
    {"id": "FON-M08", "slug": "inspection-checklist", "name": "Inspection & Checklist", "category": "Quality & Safety", "app": "apps.checklists", "desc": "Dynamic inspection templates, pass/fail item criteria, and corrective finding logs."},
    {"id": "FON-M09", "slug": "inventory-management", "name": "Inventory Management", "category": "Supply Chain", "app": "apps.inventory", "desc": "Multi-warehouse bins, double-entry stock ledger, reservations, issuance, and reorder alerts."},
    {"id": "FON-M10", "slug": "contracts-warranty", "name": "Warranty / AMC / Contract", "category": "Commercial", "app": "apps.contracts", "desc": "Vendor agreements, warranty coverage checks, service entitlement, and expiration alerts."},
    {"id": "FON-M11", "slug": "sla-management", "name": "SLA & Escalation", "category": "Service Ops", "app": "apps.sla", "desc": "First-response and resolution deadlines, pause tracking during holds, and breach escalations."},
    {"id": "FON-M12", "slug": "qr-identification", "name": "QR / Barcode Identification", "category": "Identification", "app": "apps.identification", "desc": "Barcode/QR asset label generation, camera scanner lookup, and instant ticket logging."},
    {"id": "FON-M13", "slug": "client-portal", "name": "Client / Requester Portal", "category": "Self-Service", "app": "apps.portal", "desc": "Multi-tenant client portal for submitting tickets, tracking progress, and approving work completion."},
    {"id": "FON-M14", "slug": "analytics-reporting", "name": "Analytics & Reporting", "category": "Analytics", "app": "apps.dashboards", "desc": "Role-tailored KPI summaries: MTTR, MTBF, technician utilization, and PM compliance rates."},
    {"id": "FON-M15", "slug": "audit-traceability", "name": "Audit & Traceability", "category": "Governance", "app": "apps.audit", "desc": "Immutable, append-only security logs, state transition attributions, and compliance exports."}
]


def root(request):
    """Public landing page for all visitors and authenticated users."""
    return render(request, "public/landing.html", {"active_page": "home"})


def public_product_overview(request):
    return render(request, "public/features.html", {"active_page": "product"})


def public_product(request, slug):
    slug_lower = slug.lower().strip()
    item = get_catalog_item("product", slug_lower)
    if not item:
        raise Http404(f"Product '{slug}' not found.")
    return render(
        request,
        "public/detail.html",
        {
            "active_page": "product",
            "category": "product",
            "section_name": "Product",
            "section_url": "/product/",
            "item": item,
            "selected_slug": slug_lower,
        },
    )


def public_features(request):
    return render(request, "public/features.html", {"active_page": "features"})


def public_solutions(request):
    return render(request, "public/solutions.html", {"active_page": "solutions"})


def public_solution(request, slug):
    slug_lower = slug.lower().strip()
    item = get_catalog_item("solutions", slug_lower)
    if not item:
        raise Http404(f"Solution '{slug}' not found.")
    canonical_slug = next((k for k, v in DETAIL_PAGES.items() if v == item), slug_lower)
    return render(
        request,
        "public/detail.html",
        {
            "active_page": "solutions",
            "category": "solutions",
            "section_name": "Solutions",
            "section_url": "/solutions/",
            "item": item,
            "selected_slug": canonical_slug,
        },
    )


def public_modules(request):
    return render(request, "public/modules.html", {"active_page": "modules", "module_list": PRD_MODULES})


def public_module(request, module_id):
    slug_lower = module_id.lower().strip()
    item = get_catalog_item("modules", slug_lower)
    if not item:
        raise Http404(f"Module '{module_id}' not found.")
    canonical_slug = next((k for k, v in DETAIL_PAGES.items() if v == item), slug_lower)
    return render(
        request,
        "public/detail.html",
        {
            "active_page": "modules",
            "category": "modules",
            "section_name": "Platform",
            "section_url": "/platform/",
            "item": item,
            "selected_slug": canonical_slug,
        },
    )


def public_resources(request):
    return render(request, "public/resources.html", {"active_page": "resources"})


def public_about(request):
    return render(request, "public/about.html", {"active_page": "about"})


def client_register(request):
    """Public self-service client onboarding request. Rate-limited, honeypot-protected, and PII-minimized."""
    if request.user.is_authenticated:
        return redirect("ui:home")
    if request.method == "POST":
        if request.POST.get("website", "").strip():
            return render(
                request,
                "accounts/client_register.html",
                {"form": ClientOnboardingForm()},
                status=400,
            )

        from django.conf import settings
        from django.core.cache import caches

        from apps.core.net import client_ip

        ip = client_ip(request)
        throttle_cache = caches["login_throttle"] if "login_throttle" in settings.CACHES else caches["default"]
        throttle_key = f"client_register:{ip or 'unknown'}"
        attempts = throttle_cache.get(throttle_key, 0)
        if attempts >= 5:
            form = ClientOnboardingForm(request.POST)
            form.add_error(None, "Too many registration requests. Please try again later.")
            return render(request, "accounts/client_register.html", {"form": form}, status=429)

        form = ClientOnboardingForm(request.POST)
        if form.is_valid():
            throttle_cache.set(throttle_key, attempts + 1, timeout=900)
            email = form.cleaned_data["email"].strip().lower()
            company = form.cleaned_data["company_name"].strip()
            name = form.cleaned_data["full_name"].strip()
            phone = form.cleaned_data.get("phone", "").strip()
            facility_address = form.cleaned_data.get("facility_address", "").strip()
            service_scope = form.cleaned_data.get("service_scope", "").strip()

            from .models import ClientOnboardingRequest

            onboarding_req = ClientOnboardingRequest.objects.create(
                full_name=name,
                email=email,
                phone=phone,
                company_name=company,
                facility_address=facility_address,
                service_scope=service_scope,
                ip_address=ip,
            )
            email_domain = email.split("@", 1)[1] if "@" in email else ""
            AuditLog.objects.create(
                action="portal.client_onboarding_requested",
                target_id=str(onboarding_req.pk),
                target_repr=f"Client Request: {company}",
                metadata={
                    "company_name": company,
                    "email_domain": email_domain,
                    "has_phone": bool(phone),
                    "has_address": bool(facility_address),
                },
                ip_address=ip,
            )
            return render(request, "accounts/client_register.html", {
                "submitted": True,
                "submitted_name": name,
                "submitted_company": company,
                "submitted_email": email,
            })
    else:
        form = ClientOnboardingForm()
    return render(request, "accounts/client_register.html", {"form": form})


def public_privacy_policy(request):
    return render(
        request,
        "public/privacy_policy.html",
        {
            "active_page": "privacy_policy",
            "active_legal": "privacy-policy",
            "page_title": "Privacy Policy & Data Protection",
        },
    )


def public_terms_of_service(request):
    return render(
        request,
        "public/terms_of_service.html",
        {
            "active_page": "terms_of_service",
            "active_legal": "terms-of-service",
            "page_title": "Terms of Service & Agreement",
        },
    )


def public_disclaimer(request):
    return render(
        request,
        "public/disclaimer.html",
        {
            "active_page": "disclaimer",
            "active_legal": "disclaimer",
            "page_title": "Enterprise System Disclaimer",
        },
    )


def public_cookie_policy(request):
    return render(
        request,
        "public/cookie_policy.html",
        {
            "active_page": "cookie_policy",
            "active_legal": "cookie-policy",
            "page_title": "Cookie & Session Policy",
        },
    )


def public_legal(request, slug):
    dedicated_views = {
        "privacy-policy": public_privacy_policy,
        "terms-of-service": public_terms_of_service,
        "terms-and-conditions": public_terms_of_service,
        "disclaimer": public_disclaimer,
        "cookie-policy": public_cookie_policy,
    }
    if slug in dedicated_views:
        return dedicated_views[slug](request)
    if slug == "sitemap":
        return public_sitemap(request)
    return render(
        request,
        "public/legal.html",
        {
            "active_page": "legal",
            "selected_slug": slug,
            "title": "Legal Notice",
            "content": "<p>Legal terms and conditions apply as specified in project governance documentation.</p>",
        },
    )


def public_contact_sales(request):
    return render(request, "public/contact_sales.html", {"active_page": "contact_sales"})


def public_sitemap(request):
    title = "Platform Sitemap & Directory"
    content = (
        "<p class='lead text-dark'>Complete architectural and navigational directory of FieldOps Nexus public portals and operational interfaces.</p>"
        "<div class='row g-4 mt-3'>"
        "  <div class='col-md-6'>"
        "    <div class='p-3 border rounded-3 bg-light h-100'>"
        "      <h5 class='h6 fw-bold text-uppercase text-primary mb-3'>Core Platform &amp; Workflows</h5>"
        "      <ul class='list-unstyled small mb-0 d-flex flex-column gap-2'>"
        "        <li><a href='/' class='text-decoration-none fw-semibold'>&rarr; Home &amp; Enterprise Landing</a></li>"
        "        <li><a href='/features/' class='text-decoration-none fw-semibold'>&rarr; Features &amp; 8-Stage Connected Service Flow</a></li>"
        "        <li><a href='/product/' class='text-decoration-none fw-semibold'>&rarr; Product Architecture Overview</a></li>"
        "        <li><a href='/platform/' class='text-decoration-none fw-semibold'>&rarr; Platform Capabilities Index</a></li>"
        "      </ul>"
        "    </div>"
        "  </div>"
        "  <div class='col-md-6'>"
        "    <div class='p-3 border rounded-3 bg-light h-100'>"
        "      <h5 class='h6 fw-bold text-uppercase text-primary mb-3'>Enterprise Platform</h5>"
        "      <ul class='list-unstyled small mb-0 d-flex flex-column gap-2'>"
        "        <li><a href='/platform/asset-management/' class='text-decoration-none'>&bull; Asset Management &amp; Telemetry</a></li>"
        "        <li><a href='/platform/service-management/' class='text-decoration-none'>&bull; Service Requests &amp; Triage</a></li>"
        "        <li><a href='/platform/work-order-management/' class='text-decoration-none'>&bull; Work Order Formulation &amp; Execution</a></li>"
        "        <li><a href='/platform/analytics-reporting/' class='text-decoration-none'>&bull; Analytics &amp; Operational Intelligence</a></li>"
        "      </ul>"
        "    </div>"
        "  </div>"
        "  <div class='col-md-6'>"
        "    <div class='p-3 border rounded-3 bg-light h-100'>"
        "      <h5 class='h6 fw-bold text-uppercase text-primary mb-3'>Industry Solutions</h5>"
        "      <ul class='list-unstyled small mb-0 d-flex flex-column gap-2'>"
        "        <li><a href='/solutions/enterprise-operations/' class='text-decoration-none'>&bull; Enterprise Operations</a></li>"
        "        <li><a href='/solutions/manufacturing/' class='text-decoration-none'>&bull; Industrial Manufacturing</a></li>"
        "        <li><a href='/solutions/facilities/' class='text-decoration-none'>&bull; Facilities Management</a></li>"
        "        <li><a href='/solutions/service-maintenance/' class='text-decoration-none'>&bull; Field Service &amp; Maintenance</a></li>"
        "      </ul>"
        "    </div>"
        "  </div>"
        "  <div class='col-md-6'>"
        "    <div class='p-3 border rounded-3 bg-light h-100'>"
        "      <h5 class='h6 fw-bold text-uppercase text-primary mb-3'>Governance, Company &amp; Legal</h5>"
        "      <ul class='list-unstyled small mb-0 d-flex flex-column gap-2'>"
        "        <li><a href='/about/' class='text-decoration-none'>&bull; About Us &amp; Mission</a></li>"
        "        <li><a href='/resources/' class='text-decoration-none'>&bull; Resources &amp; Documentation</a></li>"
        "        <li><a href='/legal/privacy-policy/' class='text-decoration-none'>&bull; Privacy Policy &amp; Data Protection</a></li>"
        "        <li><a href='/legal/terms-of-service/' class='text-decoration-none'>&bull; Terms of Service</a></li>"
        "        <li><a href='/legal/disclaimer/' class='text-decoration-none'>&bull; Enterprise Disclaimer</a></li>"
        "        <li><a href='/legal/cookie-policy/' class='text-decoration-none'>&bull; Cookie &amp; Session Policy</a></li>"
        "      </ul>"
        "    </div>"
        "  </div>"
        "</div>"
    )
    return render(request, "public/legal.html", {"active_page": "sitemap", "selected_slug": "sitemap", "title": title, "content": content})


class ActivityEntry:
    def __init__(self, action: str, occurred_at, actor_email: str = "system", target_repr: str = ""):
        self.action = action
        self.occurred_at = occurred_at
        self.actor_email = actor_email
        self.target_repr = target_repr


ROLE_PERSONA_CONFIG = {
    "owner": {
        "badge": "System Administration & Governance",
        "title": "Operations & Enterprise Overview",
        "role_name": "Organization Owner",
        "subtitle": "Complete tenant governance, administrative oversight, and organizational metrics.",
    },
    "admin": {
        "badge": "System Administration & Governance",
        "title": "Operations & Governance Overview",
        "role_name": "Organization Admin",
        "subtitle": "System configuration, user administration, roles, and facility master records.",
    },
    "operations_manager": {
        "badge": "Field Operations & Strategy",
        "title": "Operations Management Overview",
        "role_name": "Head of Operations",
        "subtitle": "Holistic view of facility sites, equipment assets, work orders, and field operations.",
    },
    "asset_manager": {
        "badge": "Asset Lifecycle & Operations",
        "title": "Asset Management & Master Registry",
        "role_name": "Principal Asset Manager",
        "subtitle": "Physical equipment master, plant hierarchy, meter telemetry, and warranty agreements.",
    },
    "maintenance_planner": {
        "badge": "Maintenance Planning & PM",
        "title": "Preventive Maintenance & Job Planning",
        "role_name": "Senior Maintenance Planner",
        "subtitle": "Time and meter-based recurrence Maintenance plans, job specifications, and PM work order backlog.",
    },
    "service_dispatcher": {
        "badge": "Service Dispatch & Operations",
        "title": "Operational Overview",
        "role_name": "Service Dispatcher",
        "subtitle": "Incident triage, work order planning, technician dispatch, and SLA coordination.",
    },
    "technician": {
        "badge": "Field Mobility & Execution",
        "title": "Field Technician Workspace",
        "role_name": "Lead Field Technician",
        "subtitle": "Assigned job queue, dynamic inspection checklists, parts consumption, and labor tracking.",
    },
    "field_technician": {
        "badge": "Field Mobility & Execution",
        "title": "Field Technician Workspace",
        "role_name": "Lead Field Technician",
        "subtitle": "Assigned job queue, dynamic inspection checklists, parts consumption, and labor tracking.",
    },
    "supervisor": {
        "badge": "Maintenance Supervision & Oversight",
        "title": "Maintenance Supervision & Review Cockpit",
        "role_name": "Maintenance Supervisor",
        "subtitle": "Job completion sign-offs, closure approvals, safety findings, and SLA breach management.",
    },
    "stores_manager": {
        "badge": "Supply Chain & Warehouses",
        "title": "Stores & Spare Parts Inventory",
        "role_name": "Stores & Inventory Manager",
        "subtitle": "Part master catalog, multi-warehouse stock levels, reservations, and stock movements.",
    },
    "stores_inventory": {
        "badge": "Supply Chain & Warehouses",
        "title": "Stores & Spare Parts Inventory",
        "role_name": "Stores & Inventory Manager",
        "subtitle": "Part master catalog, multi-warehouse stock levels, reservations, and stock movements.",
    },
    "service_manager": {
        "badge": "Service Quality & Contract Management",
        "title": "Service Operations & SLA Management",
        "role_name": "Service & SLA Manager",
        "subtitle": "Contractual SLA targets, breach escalation review, customer portal, and AMC contracts.",
    },
    "auditor": {
        "badge": "Governance, Risk & Compliance",
        "title": "Compliance & Audit Traceability",
        "role_name": "Compliance & Audit Officer",
        "subtitle": "Immutable security ledger, state change attributions, inspection compliance, and reports.",
    },
    "compliance": {
        "badge": "Governance, Risk & Compliance",
        "title": "Compliance & Audit Traceability",
        "role_name": "Compliance & Audit Officer",
        "subtitle": "Immutable security ledger, state change attributions, inspection compliance, and reports.",
    },
}


@login_required
def home(request):
    """Org dashboard. Dynamically renders role-tailored metrics, shortcuts, and activity (PRD §3.2)."""
    from django.db.models import F
    from django.urls import reverse

    from apps.assets.models import Asset, AssetComponent, AssetMeter
    from apps.checklists.models import ChecklistTemplate, Inspection
    from apps.contracts.models import CoverageAgreement
    from apps.incidents.models import ServiceRequest
    from apps.inventory.models import (
        Part,
        PartReservation,
        StockBalance,
        StockMovement,
        Warehouse,
        WorkOrderPart,
    )
    from apps.portal.models import PortalAccount
    from apps.rbac.models import MembershipRole
    from apps.sla.models import SLABreach
    from apps.workorders.models import WorkOrder

    if getattr(request.user, "is_platform_admin", False) or getattr(request.user, "is_superuser", False):
        return redirect("platform_admin:organizations")

    if request.tenant_error:
        return render(request, "errors/tenant.html", {"code": request.tenant_error}, status=403)
    if request.membership is None:
        return redirect("ui:choose_org")
    if is_client_membership(request.membership):
        return redirect("portal:dashboard")

    org = request.organization
    perms = rbac.membership_permissions(request.membership)
    client_allowed = {
        "incident.report_owned", "incident.view_owned", "incident.view_assigned",
        "incident.attach", "incident.confirm", "qr.scan"
    }
    if perms and all(p.startswith("portal.request.") or p in client_allowed for p in perms):
        return redirect("portal:dashboard")

    role_keys = set(
        MembershipRole.objects.filter(membership=request.membership).values_list("role__system_key", flat=True)
    )
    is_owner = rbac.is_owner(request.membership)
    is_admin = "admin" in role_keys or (
        rbac.has_permission(request.membership, "role.manage")
        or rbac.has_permission(request.membership, "organization.update")
    )

    # Resolve primary role persona
    if is_owner:
        persona_key = "owner"
    elif is_admin:
        persona_key = "admin"
    else:
        persona_order = [
            "operations_manager", "asset_manager", "maintenance_planner",
            "service_dispatcher", "supervisor", "stores_manager", "stores_inventory",
            "service_manager", "auditor", "compliance", "technician", "field_technician"
        ]
        persona_key = next((k for k in persona_order if k in role_keys), None)
        if not persona_key:
            if rbac.has_permission(request.membership, "inventory.view") and not rbac.has_permission(request.membership, "work_order.view"):
                persona_key = "stores_manager"
            elif rbac.has_permission(request.membership, "maintenance.view"):
                persona_key = "maintenance_planner"
            elif rbac.has_permission(request.membership, "asset.view") and not rbac.has_permission(request.membership, "work_order.view"):
                persona_key = "asset_manager"
            elif rbac.has_permission(request.membership, "work_order.view_assigned") and not rbac.has_permission(request.membership, "work_order.view"):
                persona_key = "technician"
            elif rbac.has_permission(request.membership, "audit.view"):
                persona_key = "auditor"
            else:
                persona_key = "operations_manager"

    persona = ROLE_PERSONA_CONFIG.get(persona_key, ROLE_PERSONA_CONFIG["operations_manager"])

    kpi_cards = []
    shortcuts = []
    header_actions = []
    recent = []
    activity_title = "Recent Operational Activity"
    activity_link = ""
    activity_link_label = ""

    # Standard stats mapping for backwards-compatibility
    can_view_users = rbac.has_permission_anywhere(request.membership, "user.view")
    can_view_roles = rbac.has_permission_anywhere(request.membership, "role.view")
    can_view_assets = rbac.has_permission_anywhere(request.membership, "asset.view")
    can_view_sites = rbac.has_permission_anywhere(request.membership, "site.view")
    can_view_work_orders = (
        rbac.has_permission_anywhere(request.membership, "work_order.view")
        or rbac.has_permission_anywhere(request.membership, "work_order.view_assigned")
    )
    can_view_incidents = (
        rbac.has_permission_anywhere(request.membership, "incident.view")
        or rbac.has_permission_anywhere(request.membership, "incident.view_assigned")
    )
    capacity_summary = None
    current_in_progress_job = None
    assigned_work_orders = []

    from apps.assets import selectors as asset_selectors
    from apps.incidents import selectors as incident_selectors
    from apps.maintenance import selectors as maintenance_selectors
    from apps.sites import selectors as site_selectors
    from apps.workorders import selectors as wo_selectors

    TERMINAL_WO_STATUSES = [WorkOrder.Status.COMPLETED, WorkOrder.Status.CLOSED, WorkOrder.Status.CANCELLED]

    if can_view_work_orders:
        open_wo_qs = wo_selectors.work_order_list(request.membership, org).exclude(status__in=TERMINAL_WO_STATUSES)
        open_wo_count = open_wo_qs.count()
    else:
        open_wo_count = 0

    stats = {
        "active_members": Membership.objects.for_organization(org).filter(status=Membership.Status.ACTIVE).count() if can_view_users else 0,
        "pending_invites": Membership.objects.for_organization(org).filter(status=Membership.Status.INVITED).count() if can_view_users else 0,
        "roles": Role.objects.for_organization(org).count() if can_view_roles else 0,
        "total_assets": asset_selectors.assets_for(request.membership, org).exclude(status__in=["RETIRED", "DISPOSED"]).count() if can_view_assets else 0,
        "total_sites": site_selectors.sites_for(request.membership, org).filter(status="ACTIVE").count() if can_view_sites else 0,
        "open_work_orders": open_wo_count,
    }

    # Build Role-Tailored KPIs, Shortcuts, Actions, and Recent Activity
    if persona_key in ("owner", "admin"):
        kpi_cards = [
            {"title": "Active Users", "value": stats["active_members"], "subtitle": "Active tenant memberships", "tone": "accent", "icon": "people"},
            {"title": "Pending Invitations", "value": stats["pending_invites"], "subtitle": "Pending activation links", "tone": "warning", "icon": "clock"},
            {"title": "RBAC Roles", "value": stats["roles"], "subtitle": "Configured system & custom roles", "tone": "gold", "icon": "shield"},
            {"title": "Facility Sites", "value": stats["total_sites"], "subtitle": "Active physical plant sites", "tone": "accent", "icon": "building"},
            {"title": "Master Assets", "value": stats["total_assets"], "subtitle": "Operating plant & facility assets", "tone": "accent", "icon": "box"},
        ]
        shortcuts = [
            {"label": "Operations Analytics", "url": reverse("dashboards:hub"), "icon": "activity"},
            {"label": "Work Order Board", "url": reverse("workorders:list"), "icon": "clipboard"},
            {"label": "Facility Sites", "url": reverse("sites:list"), "icon": "building"},
            {"label": "Users & Access", "url": reverse("tenancy:members"), "icon": "people"},
            {"label": "Roles & Permissions", "url": reverse("rbac:roles"), "icon": "shield"},
            {"label": "Immutable Audit Trail", "url": reverse("audit:list"), "icon": "clock"},
        ]
        header_actions = [
            {"label": "Analytics Hub", "url": reverse("dashboards:hub"), "icon": "activity"},
            {"label": "Work Orders", "url": reverse("workorders:list"), "icon": "clipboard"},
            {"label": "Audit Trail", "url": reverse("audit:list"), "icon": "shield"},
        ]
        if rbac.has_permission(request.membership, "audit.view"):
            recent = list(AuditLog.objects.for_organization(org)[:8])
            activity_title = "Recent Immutable Audit Activity"
            activity_link = reverse("audit:list")
            activity_link_label = "Full Audit Trail →"

    elif persona_key == "asset_manager":
        active_contracts = CoverageAgreement.objects.for_organization(org).filter(is_active=True).count() if rbac.has_permission(request.membership, "contract.view") else 0
        hierarchy_components = AssetComponent.objects.for_organization(org).count() if can_view_assets else 0
        active_meters = AssetMeter.objects.for_organization(org).filter(is_active=True).count() if can_view_assets else 0
        kpi_cards = [
            {"title": "Master Assets", "value": stats["total_assets"], "subtitle": "Operating plant & facility assets", "tone": "accent", "icon": "box"},
            {"title": "Facility Sites", "value": stats["total_sites"], "subtitle": "Active physical plant sites", "tone": "gold", "icon": "building"},
            {"title": "Hierarchy Components", "value": hierarchy_components, "subtitle": "Parent-child equipment hierarchy", "tone": "accent", "icon": "grid"},
            {"title": "Active Warranties/AMCs", "value": active_contracts, "subtitle": "Equipment coverage agreements", "tone": "warning", "icon": "shield"},
        ]
        shortcuts = [
            {"label": "Asset Registry", "url": reverse("assets:list"), "icon": "box"},
            {"label": "Asset Hierarchy", "url": reverse("assets:hierarchy_hub"), "icon": "grid"},
            {"label": "Stock Movements", "url": reverse("inventory:movements"), "icon": "clipboard"},
            {"label": "Warranties & Contracts", "url": reverse("contracts:agreements"), "icon": "shield"},
        ]
        header_actions = [
            {"label": "Asset Registry", "url": reverse("assets:list"), "icon": "box"},
            {"label": "Asset Hierarchy", "url": reverse("assets:hierarchy_hub"), "icon": "grid"},
            {"label": "Scan QR", "url": reverse("identification:scan"), "icon": "qr"},
        ]
        recent_objs = Asset.objects.for_organization(org).order_by("-updated_at")[:8]
        recent = [ActivityEntry(f"Asset [{a.status}]: {a.asset_tag}", a.updated_at or a.created_at, "operations", a.name) for a in recent_objs]
        activity_title = "Recent Asset Updates"
        activity_link = reverse("assets:list")
        activity_link_label = "Asset Registry →"

    elif persona_key == "maintenance_planner":
        can_maint = rbac.has_permission_anywhere(request.membership, "maintenance.view")
        can_wo = rbac.has_permission_anywhere(request.membership, "work_order.view")
        can_chk = rbac.has_permission_anywhere(request.membership, "checklist.view")

        plans_qs = maintenance_selectors.plans_for(request.membership, org) if can_maint else None
        schedules_qs = maintenance_selectors.schedules_for(request.membership, org).filter(is_active=True, plan__is_active=True) if can_maint else None
        pm_wos_qs = (
            wo_selectors.work_order_list(request.membership, org)
            .filter(work_type=WorkOrder.WorkType.PREVENTIVE)
            .exclude(status__in=TERMINAL_WO_STATUSES)
            if can_wo
            else WorkOrder.objects.none()
        )

        kpi_cards = []
        if can_maint:
            active_pms = plans_qs.filter(is_active=True).count()
            due_schedules_count = schedules_qs.filter(next_due_date__lte=timezone.localdate()).count()
            kpi_cards.append({
                "title": "Active PM Plans",
                "value": active_pms,
                "subtitle": "Active recurrence plans",
                "tone": "accent",
                "icon": "wrench",
            })
            kpi_cards.append({
                "title": "Due PM Schedules",
                "value": due_schedules_count,
                "subtitle": "Time-based schedules due today/overdue",
                "tone": "warning",
                "icon": "clock",
            })
        if can_wo:
            backlog = pm_wos_qs.filter(status__in=[WorkOrder.Status.DRAFT, WorkOrder.Status.PLANNED]).count()
            kpi_cards.append({
                "title": "PM Planning Backlog",
                "value": backlog,
                "subtitle": "Draft & planned PM orders",
                "tone": "gold",
                "icon": "clipboard",
            })
        if can_chk:
            checklists = ChecklistTemplate.objects.for_organization(org).exclude(status="ARCHIVED").count()
            kpi_cards.append({
                "title": "Checklist Templates",
                "value": checklists,
                "subtitle": "Active PM & inspection templates",
                "tone": "accent",
                "icon": "list-check",
            })

        planner_show_schedules = can_maint
        planner_show_work_orders = can_wo
        planner_due_schedules = list(
            schedules_qs.select_related("plan__site", "plan__asset", "meter")
            .order_by("next_due_date", "created_at")[:6]
        ) if can_maint else []

        planner_work_orders = list(
            pm_wos_qs.filter(status__in=[WorkOrder.Status.DRAFT, WorkOrder.Status.PLANNED, WorkOrder.Status.ASSIGNED])
            .select_related("site", "asset", "assigned_to__user")
            .order_by("-created_at")[:6]
        ) if can_wo else []

        shortcuts = [
            {"label": "Maintenance Plans", "url": reverse("maintenance:plans"), "icon": "wrench"},
            {"label": "Due & Upcoming PMs", "url": reverse("maintenance:due"), "icon": "clock"},
            {"label": "PM History", "url": reverse("maintenance:history"), "icon": "list-check"},
            {"label": "Work Orders", "url": reverse("workorders:list"), "icon": "clipboard"},
            {"label": "Checklists", "url": reverse("checklists:list"), "icon": "list-check"},
            {"label": "Inspections", "url": reverse("checklists:inspections"), "icon": "clipboard"},
            {"label": "Assets", "url": reverse("assets:list"), "icon": "box"},
            {"label": "Analytics Hub", "url": reverse("dashboards:hub") + "?section=maintenance", "icon": "activity"},
        ]
        header_actions = [
            {"label": "Maintenance Plans", "url": reverse("maintenance:plans"), "icon": "wrench"},
            {"label": "Due & Upcoming", "url": reverse("maintenance:due"), "icon": "clock"},
            {"label": "Work Orders", "url": reverse("workorders:list"), "icon": "clipboard"},
        ]
        if can_wo:
            recent_objs = pm_wos_qs.select_related("assigned_to__user").order_by("-created_at")[:8]
            recent = [
                ActivityEntry(
                    f"PM Work Order [{w.status}]: {w.order_number}",
                    w.updated_at or w.created_at,
                    getattr(w.assigned_to.user, "email", "unassigned") if w.assigned_to else "unassigned",
                    w.title,
                )
                for w in recent_objs
            ]
        else:
            recent = []
        activity_title = "Recent Preventive Work Orders"
        activity_link = reverse("maintenance:due") if can_maint else ""
        activity_link_label = "Due Maintenance →" if can_maint else ""

    elif persona_key == "service_dispatcher":
        from django.db.models import Count
        can_inc = rbac.has_permission_anywhere(request.membership, "incident.view")
        can_wo = rbac.has_permission_anywhere(request.membership, "work_order.view")
        can_sla = rbac.has_permission_anywhere(request.membership, "sla.view")
        can_site = rbac.has_permission_anywhere(request.membership, "site.view")

        disp_reqs = incident_selectors.requests_for(request.membership, org) if can_inc else ServiceRequest.objects.none()
        disp_wos = wo_selectors.work_order_list(request.membership, org) if can_wo else WorkOrder.objects.none()

        open_reqs_qs = disp_reqs.exclude(status__in=["CLOSED", "REJECTED", "CANCELLED"])
        open_wos_qs = disp_wos.exclude(status__in=TERMINAL_WO_STATUSES)

        kpi_cards = [
            {
                "title": "Open Incidents",
                "value": open_reqs_qs.count() if can_inc else 0,
                "subtitle": "Unresolved field incidents",
                "tone": "danger" if (can_inc and open_reqs_qs.count() > 0) else "accent",
                "icon": "bell",
            },
            {
                "title": "Facility Sites",
                "value": stats.get("total_sites", 0),
                "subtitle": "Active physical plant sites",
                "tone": "gold",
                "icon": "building",
            },
        ]
        if can_wo:
            dispatch_queue_count = open_wos_qs.filter(status__in=["DRAFT", "PLANNED", "ASSIGNED"]).count()
            active_dispatched = disp_wos.filter(status__in=["DISPATCHED", "IN_PROGRESS", "ON_HOLD"]).count()
            kpi_cards.append({
                "title": "Dispatch Queue",
                "value": dispatch_queue_count,
                "subtitle": "Draft, planned & assigned orders",
                "tone": "accent",
                "icon": "clipboard",
            })
            kpi_cards.append({
                "title": "Active Dispatched",
                "value": active_dispatched,
                "subtitle": "Dispatched, in-progress & on-hold",
                "tone": "gold",
                "icon": "activity",
            })
        if can_sla:
            breaches = rbac.site_scope(request.membership, "sla.view").filter(
                SLABreach.objects.for_organization(org), "site_id"
            ).count()
            kpi_cards.append({
                "title": "SLA Breaches",
                "value": breaches,
                "subtitle": "Missed response / resolution targets",
                "tone": "danger",
                "icon": "clock",
            })

        dispatcher_requests = list(
            disp_reqs.filter(status__in=["NEW", "TRIAGED", "APPROVED"])
            .select_related("site", "asset", "reported_by__user")
            .order_by("-created_at")[:6]
        ) if can_inc else []

        dispatcher_work_orders = list(
            open_wos_qs.filter(status__in=["DRAFT", "PLANNED", "ASSIGNED", "ON_HOLD"])
            .select_related("site", "asset", "assigned_to__user")
            .order_by("-updated_at", "-created_at")[:6]
        ) if can_wo else []

        if can_site and (can_inc or can_wo):
            inc_by_site = dict(open_reqs_qs.values_list("site_id").annotate(cnt=Count("pk"))) if can_inc else {}
            wo_by_site = dict(open_wos_qs.values_list("site_id").annotate(cnt=Count("pk"))) if can_wo else {}
            unassigned_by_site = dict(
                open_wos_qs.filter(assigned_to__isnull=True).values_list("site_id").annotate(cnt=Count("pk"))
            ) if can_wo else {}
            active_sites = list(site_selectors.sites_for(request.membership, org).filter(status="ACTIVE").order_by("code")[:12])
            site_stats = [
                {
                    "id": s.pk,
                    "code": s.code,
                    "name": s.name,
                    "open_incidents": inc_by_site.get(s.pk, 0),
                    "open_work_orders": wo_by_site.get(s.pk, 0),
                    "unassigned_orders": unassigned_by_site.get(s.pk, 0),
                }
                for s in active_sites
            ]
        else:
            site_stats = []

        shortcuts = [
            {"label": "Incidents & Requests", "url": reverse("incidents:list"), "icon": "bell"},
            {"label": "Work Order Board", "url": reverse("workorders:list"), "icon": "clipboard"},
            {"label": "Inspections", "url": reverse("checklists:inspections"), "icon": "list-check"},
            {"label": "Assets", "url": reverse("assets:list"), "icon": "box"},
            {"label": "SLA & Escalation", "url": reverse("sla:trackings"), "icon": "clock"},
            {"label": "Service Analytics", "url": reverse("dashboards:hub") + "?section=service", "icon": "activity"},
        ]
        header_actions = [
            {"label": "Incidents & Requests", "url": reverse("incidents:list"), "icon": "bell"},
            {"label": "Work Order Board", "url": reverse("workorders:list"), "icon": "clipboard"},
        ]
        if can_inc:
            recent_qs = disp_reqs.select_related("reported_by__user").order_by("-created_at")
            recent_page_obj, preserved_params = paginate_dashboard_queryset(request, recent_qs, page_param="activity_page", per_page=8)
            recent = [
                ActivityEntry(
                    f"Service Request [{r.status}]: {r.number}",
                    r.created_at,
                    getattr(r.reported_by.user, "email", "system") if r.reported_by else "system",
                    r.title,
                )
                for r in recent_page_obj
            ]
        else:
            recent = []
        activity_title = "Recent Incident & Service Calls"
        activity_link = reverse("incidents:list") if can_inc else ""
        activity_link_label = "All Incidents →" if can_inc else ""

    elif persona_key in ("technician", "field_technician"):
        from apps.workspace import selectors as workspace_selectors
        capacity_summary = workspace_selectors.daily_capacity_summary(request.membership)
        current_in_progress_job = (
            WorkOrder.objects.for_organization(org)
            .filter(assigned_to=request.membership, status="IN_PROGRESS")
            .select_related("site", "asset")
            .first()
        )
        assigned_work_orders = list(
            WorkOrder.objects.for_organization(org)
            .filter(
                assigned_to=request.membership,
                status__in=["IN_PROGRESS", "DISPATCHED", "ON_HOLD", "ASSIGNED", "PLANNED", "SUPERVISOR_REVIEW", "COMPLETED"],
            )
            .select_related("site", "asset")
            .order_by("-status", "-priority", "planned_start", "due_at")[:8]
        )
        my_assigned = WorkOrder.objects.for_organization(org).filter(assigned_to=request.membership).exclude(status__in=TERMINAL_WO_STATUSES).count()
        my_active = WorkOrder.objects.for_organization(org).filter(assigned_to=request.membership, status="IN_PROGRESS").count()
        my_completed = WorkOrder.objects.for_organization(org).filter(assigned_to=request.membership, status__in=["COMPLETED", "CLOSED"]).count()
        my_inspections = Inspection.objects.for_organization(org).filter(Q(started_by=request.membership) | Q(completed_by=request.membership)).count()
        kpi_cards = [
            {"title": "My Active Jobs", "value": my_assigned, "subtitle": "Current jobs assigned to you", "tone": "accent", "icon": "wrench"},
            {"title": "In Progress", "value": my_active, "subtitle": "Work orders currently clocked in", "tone": "warning", "icon": "activity"},
            {"title": "Completed Jobs", "value": my_completed, "subtitle": "Successfully resolved orders", "tone": "gold", "icon": "clipboard-check"},
            {"title": "My Inspections", "value": my_inspections, "subtitle": "Checklist audits conducted", "tone": "accent", "icon": "list-check"},
        ]
        can_view_inspections = rbac.has_permission_anywhere(request.membership, "inspection.view")
        shortcuts = [
            {"label": "Technician Workspace", "url": reverse("workspace:my_jobs"), "icon": "wrench"},
            {"label": "My Work Cockpit", "url": reverse("dashboards:my_work"), "icon": "activity"},
            {"label": "Scan Asset Label", "url": reverse("identification:scan"), "icon": "qr"},
            {"label": "Checklist Inspections" if can_view_inspections else "My Work Orders",
             "url": reverse("checklists:inspections") if can_view_inspections else reverse("workorders:mine"),
             "icon": "list-check" if can_view_inspections else "clipboard"},
        ]
        header_actions = [
            {"label": "My Jobs", "url": reverse("workspace:my_jobs"), "icon": "wrench"},
            {"label": "Scan QR", "url": reverse("identification:scan"), "icon": "qr"},
        ]
        recent_objs = WorkOrder.objects.for_organization(org).filter(assigned_to=request.membership).order_by("-updated_at")[:8]
        recent = [ActivityEntry(f"Work Order [{w.status}]: {w.order_number}", w.updated_at or w.created_at, request.user.email, w.title) for w in recent_objs]
        activity_title = "My Assigned Job Activity"
        activity_link = reverse("workspace:my_jobs")
        activity_link_label = "Technician Workspace →"

    elif persona_key == "supervisor":
        pending_rev = WorkOrder.objects.for_organization(org).filter(status__in=[WorkOrder.Status.SUPERVISOR_REVIEW, WorkOrder.Status.COMPLETED]).count()
        active_orders = WorkOrder.objects.for_organization(org).filter(status__in=["DISPATCHED", "IN_PROGRESS", "ON_HOLD"]).count()
        breaches = SLABreach.objects.for_organization(org).count()
        inspections = Inspection.objects.for_organization(org).count()
        kpi_cards = [
            {"title": "Pending Review", "value": pending_rev, "subtitle": "Completed jobs awaiting closure", "tone": "warning", "icon": "clipboard-check"},
            {"title": "Active Field Jobs", "value": active_orders, "subtitle": "Work orders currently in execution", "tone": "accent", "icon": "clipboard"},
            {"title": "SLA Breaches", "value": breaches, "subtitle": "Response / resolution violations", "tone": "danger", "icon": "alert-triangle"},
            {"title": "Inspections Conducted", "value": inspections, "subtitle": "Quality & safety inspections", "tone": "gold", "icon": "shield"},
        ]
        shortcuts = [
            {"label": "Work Order Review Board", "url": reverse("workorders:list") + "?status=SUPERVISOR_REVIEW", "icon": "clipboard-check"},
            {"label": "Incidents & Requests", "url": reverse("incidents:list"), "icon": "bell"},
            {"label": "SLA & Escalation", "url": reverse("sla:trackings"), "icon": "clock"},
            {"label": "Operational Dashboards", "url": reverse("dashboards:hub"), "icon": "grid"},
        ]
        header_actions = [
            {"label": "Work Orders", "url": reverse("workorders:list"), "icon": "clipboard"},
            {"label": "Dashboards", "url": reverse("dashboards:hub"), "icon": "grid"},
        ]
        recent_objs = WorkOrder.objects.for_organization(org).order_by("-updated_at")[:8]
        recent = [ActivityEntry(f"Work Order [{w.status}]: {w.order_number}", w.updated_at or w.created_at, getattr(w.assigned_to.user, "email", "system") if w.assigned_to else "system", w.title) for w in recent_objs]
        activity_title = "Recent Field Job Transitions"
        activity_link = reverse("workorders:list")
        activity_link_label = "All Work Orders →"

    elif persona_key in ("stores_manager", "stores_inventory"):
        total_parts = Part.objects.for_organization(org).count()
        low_stock = StockBalance.objects.for_organization(org).filter(min_level__isnull=False, on_hand__lte=F("min_level")).count()
        warehouses = Warehouse.objects.for_organization(org).count()
        reservations = PartReservation.objects.for_organization(org).filter(status="ACTIVE").count()

        pending_requests_qs = (
            WorkOrderPart.objects.for_organization(org)
            .filter(status=WorkOrderPart.Status.REQUESTED)
            .select_related("part", "work_order", "work_order__site", "requested_by")
            .order_by("-created_at")
        )
        pending_requests_count = pending_requests_qs.count()
        stores_pending_requests = list(pending_requests_qs[:20])

        kpi_cards = [
            {"title": "Pending Requests", "value": pending_requests_count, "subtitle": "Awaiting store issue / fulfillment", "tone": "warning", "icon": "package"},
            {"title": "Cataloged Parts", "value": total_parts, "subtitle": "Active spare part SKU catalog", "tone": "accent", "icon": "box"},
            {"title": "Low Stock Alerts", "value": low_stock, "subtitle": "Items below reorder point", "tone": "danger", "icon": "alert-triangle"},
            {"title": "Storage Warehouses", "value": warehouses, "subtitle": "Active storage locations", "tone": "gold", "icon": "building"},
            {"title": "Active Reservations", "value": reservations, "subtitle": "Parts allocated to orders", "tone": "accent", "icon": "clipboard"},
        ]
        shortcuts = [
            {"label": "Pending Requests Queue", "url": reverse("inventory:requests"), "icon": "package"},
            {"label": "Spare Parts Catalog", "url": reverse("inventory:parts"), "icon": "box"},
            {"label": "Warehouse Stock", "url": reverse("inventory:stock"), "icon": "grid"},
            {"label": "Stock Reservations", "url": reverse("inventory:reservations"), "icon": "list-check"},
            {"label": "Stock Movements", "url": reverse("inventory:movements"), "icon": "clipboard"},
        ]
        header_actions = [
            {"label": "Requests Queue", "url": reverse("inventory:requests"), "icon": "package"},
            {"label": "Parts Catalog", "url": reverse("inventory:parts"), "icon": "box"},
            {"label": "Stock Ledger", "url": reverse("inventory:stock"), "icon": "grid"},
        ]
        recent_objs = StockMovement.objects.for_organization(org).select_related("part").order_by("-created_at")[:8]
        recent = [ActivityEntry(f"Stock Movement [{m.movement_type}]: {m.quantity} units", m.created_at, getattr(m.actor, "email", "warehouse") if m.actor else "warehouse", m.part.name if m.part else "") for m in recent_objs]
        activity_title = "Recent Inventory & Stock Movements"
        activity_link = reverse("inventory:movements")
        activity_link_label = "Movement Ledger →"

    elif persona_key == "service_manager":
        open_reqs = ServiceRequest.objects.for_organization(org).exclude(status__in=["CLOSED", "REJECTED", "CANCELLED"]).count()
        breaches = SLABreach.objects.for_organization(org).count()
        contracts = CoverageAgreement.objects.for_organization(org).filter(is_active=True).count()
        portal_accs = PortalAccount.objects.for_organization(org).count()
        kpi_cards = [
            {"title": "Open Service Requests", "value": open_reqs, "subtitle": "Active customer incident calls", "tone": "warning", "icon": "bell"},
            {"title": "SLA Breaches", "value": breaches, "subtitle": "SLA commitment violations", "tone": "danger", "icon": "clock"},
            {"title": "Active AMC Contracts", "value": contracts, "subtitle": "Active coverage agreements", "tone": "accent", "icon": "shield"},
            {"title": "Client Accounts", "value": portal_accs, "subtitle": "Client portal accounts", "tone": "gold", "icon": "people"},
        ]
        shortcuts = [
            {"label": "Incidents & Requests", "url": reverse("incidents:list"), "icon": "bell"},
            {"label": "SLA & Escalation", "url": reverse("sla:trackings"), "icon": "clock"},
            {"label": "Warranties & Contracts", "url": reverse("contracts:agreements"), "icon": "shield"},
            {"label": "Portal Accounts", "url": reverse("portal:accounts_list"), "icon": "people"},
        ]
        header_actions = [
            {"label": "Incidents", "url": reverse("incidents:list"), "icon": "bell"},
            {"label": "SLA Policies", "url": reverse("sla:trackings"), "icon": "clock"},
        ]
        recent_objs = ServiceRequest.objects.for_organization(org).order_by("-created_at")[:8]
        recent = [ActivityEntry(f"Service Request [{r.status}]: {r.number}", r.created_at, getattr(r.reported_by.user, "email", "system") if r.reported_by else "system", r.title) for r in recent_objs]
        activity_title = "Recent Incident & Service Escalations"
        activity_link = reverse("incidents:list")
        activity_link_label = "All Incidents →"

    elif persona_key in ("auditor", "compliance"):
        total_audits = AuditLog.objects.for_organization(org).count()
        closed_wos = WorkOrder.objects.for_organization(org).filter(status="CLOSED").count()
        breaches = SLABreach.objects.for_organization(org).count()
        inspections = Inspection.objects.for_organization(org).count()
        kpi_cards = [
            {"title": "Immutable Audit Logs", "value": total_audits, "subtitle": "Tamper-evident log entries", "tone": "accent", "icon": "shield"},
            {"title": "Closed Work Orders", "value": closed_wos, "subtitle": "Archived completed orders", "tone": "gold", "icon": "clipboard-check"},
            {"title": "SLA Breaches Audited", "value": breaches, "subtitle": "Contractual SLA exceptions", "tone": "warning", "icon": "clock"},
            {"title": "Inspections Logged", "value": inspections, "subtitle": "Safety & compliance audits", "tone": "accent", "icon": "list-check"},
        ]
        shortcuts = [
            {"label": "Immutable Audit Trail", "url": reverse("audit:list"), "icon": "shield"},
            {"label": "Compliance Reports", "url": reverse("audit:reports"), "icon": "list-check"},
            {"label": "Asset History", "url": reverse("assets:list"), "icon": "box"},
            {"label": "Work Order Ledger", "url": reverse("workorders:list"), "icon": "clipboard"},
        ]
        header_actions = [
            {"label": "Audit Trail", "url": reverse("audit:list"), "icon": "shield"},
            {"label": "Compliance Reports", "url": reverse("audit:reports"), "icon": "list-check"},
        ]
        recent = list(AuditLog.objects.for_organization(org)[:8])
        activity_title = "Recent Immutable Audit Events"
        activity_link = reverse("audit:list")
        activity_link_label = "Full Audit Trail →"

    else:  # operations_manager / fallback
        open_incidents = incident_selectors.requests_for(request.membership, org).exclude(status__in=["CLOSED", "REJECTED", "CANCELLED"]).count() if can_view_incidents else 0
        kpi_cards = [
            {"title": "Master Assets", "value": stats["total_assets"], "subtitle": "Operating plant & facility assets", "tone": "accent", "icon": "box"},
            {"title": "Facility Sites", "value": stats["total_sites"], "subtitle": "Active physical plant sites", "tone": "gold", "icon": "building"},
            {"title": "Active Work Orders", "value": stats["open_work_orders"], "subtitle": "Scheduled & in-progress jobs", "tone": "warning", "icon": "clipboard"},
            {"title": "Open Incidents", "value": open_incidents, "subtitle": "Active failure calls", "tone": "accent", "icon": "bell"},
        ]
        shortcuts = [
            {"label": "Sites & Locations", "url": reverse("sites:list"), "icon": "building"},
            {"label": "Master Assets", "url": reverse("assets:list"), "icon": "box"},
            {"label": "Work Order Board", "url": reverse("workorders:list"), "icon": "clipboard"},
            {"label": "Spare Parts Catalog", "url": reverse("inventory:parts"), "icon": "box"},
        ]
        header_actions = []
        filter_form = DashboardFilterForm(request.GET)
        filter_form.is_valid()
        if rbac.has_permission(request.membership, "audit.view"):
            recent_qs = AuditLog.objects.for_organization(org)
            recent_page_obj, preserved_params = paginate_dashboard_queryset(request, recent_qs, page_param="activity_page", per_page=8)
            recent = list(recent_page_obj)
            activity_title = "Recent Immutable Audit Activity"
            activity_link = reverse("audit:list")
            activity_link_label = "Full Audit Trail →"
        else:
            recent_qs = WorkOrder.objects.for_organization(org)
            if not rbac.has_permission_anywhere(request.membership, "work_order.view"):
                recent_qs = recent_qs.filter(assigned_to=request.membership)
            recent_page_obj, preserved_params = paginate_dashboard_queryset(request, recent_qs.order_by("-created_at"), page_param="activity_page", per_page=8)
            recent = [ActivityEntry(f"Work Order [{w.status}]: {w.order_number}", w.updated_at or w.created_at, getattr(w.assigned_to.user, "email", "system") if w.assigned_to else "system", w.title) for w in recent_page_obj]
            activity_title = "Recent Work Orders"
            activity_link = reverse("workorders:list")
            activity_link_label = "Work Order Board →"

    # Security Filter: ensure all shortcuts and header actions only include URLs the user has permission to visit
    filtered_shortcuts = []
    for s in shortcuts:
        u = s["url"]
        if "/app/organization" in u or "/app/users" in u or "/app/roles" in u:
            if not can_view_users:
                continue
        if "/app/audit" in u and not rbac.has_permission_anywhere(request.membership, "audit.view"):
            continue
        if "/app/inventory" in u and not (rbac.has_permission_anywhere(request.membership, "inventory.view") or rbac.has_permission_anywhere(request.membership, "inventory.part.view")):
            continue
        if "/app/contracts" in u and not rbac.has_permission_anywhere(request.membership, "contract.view"):
            continue
        if "/app/maintenance" in u and not rbac.has_permission_anywhere(request.membership, "maintenance.view"):
            continue
        if "/app/incidents" in u and not (rbac.has_permission_anywhere(request.membership, "incident.view") or rbac.has_permission_anywhere(request.membership, "incident.view_assigned")):
            continue
        if "/app/dashboards" in u and not u.startswith("/app/dashboards/my-work") and not (rbac.has_permission_anywhere(request.membership, "report.view") or rbac.is_owner(request.membership)):
            continue
        if "/app/sla" in u and not rbac.has_permission_anywhere(request.membership, "sla.view"):
            continue
        if "/app/inspections" in u and not rbac.has_permission_anywhere(request.membership, "inspection.view"):
            continue
        if "/app/assets" in u and not can_view_assets:
            continue
        if "/app/work-orders" in u and not can_view_work_orders:
            continue
        if "/app/checklists" in u and not rbac.has_permission_anywhere(request.membership, "checklist.view"):
            continue
        filtered_shortcuts.append(s)

    filtered_headers = []
    for h in header_actions:
        u = h["url"]
        if "/app/users" in u and not can_view_users:
            continue
        if "/app/audit" in u and not rbac.has_permission_anywhere(request.membership, "audit.view"):
            continue
        if "/app/assets" in u and not can_view_assets:
            continue
        if "/app/work-orders" in u and not can_view_work_orders:
            continue
        if "/app/inventory" in u and not (rbac.has_permission_anywhere(request.membership, "inventory.part.view") or rbac.has_permission_anywhere(request.membership, "inventory.view")):
            continue
        if "/app/maintenance" in u and not rbac.has_permission_anywhere(request.membership, "maintenance.view"):
            continue
        if "/app/incidents" in u and not rbac.has_permission_anywhere(request.membership, "incident.view"):
            continue
        if "/app/dashboards" in u and not u.startswith("/app/dashboards/my-work") and not (rbac.has_permission_anywhere(request.membership, "report.view") or rbac.is_owner(request.membership)):
            continue
        filtered_headers.append(h)

    is_tech = persona_key in ("technician", "field_technician")
    is_dispatcher = persona_key == "service_dispatcher"
    is_planner = persona_key == "maintenance_planner"
    is_stores = persona_key in ("stores_manager", "stores_inventory")
    return render(request, "ui/home.html", {
        "persona": persona,
        "recent_page_obj": locals().get("recent_page_obj"),
        "preserved_params": locals().get("preserved_params", ""),
        "filter_form": locals().get("filter_form"),
        "kpi_cards": kpi_cards,
        "shortcuts": filtered_shortcuts,
        "header_actions": filtered_headers,
        "stats": stats,
        "site_stats": locals().get("site_stats", []),
        "recent": recent,
        "activity_title": activity_title,
        "activity_link": activity_link,
        "activity_link_label": activity_link_label,
        "can_view_users": can_view_users,
        "can_view_assets": can_view_assets,
        "is_technician": is_tech,
        "is_dispatcher": is_dispatcher,
        "is_planner": is_planner,
        "is_stores_manager": is_stores,
        "stores_pending_requests": locals().get("stores_pending_requests", []),
        "stores_pending_count": locals().get("pending_requests_count", 0),
        "dispatcher_requests": locals().get("dispatcher_requests", []),
        "dispatcher_work_orders": locals().get("dispatcher_work_orders", []),
        "planner_show_schedules": locals().get("planner_show_schedules", False),
        "planner_show_work_orders": locals().get("planner_show_work_orders", False),
        "planner_due_schedules": locals().get("planner_due_schedules", []),
        "planner_work_orders": locals().get("planner_work_orders", []),
        "current_in_progress_job": current_in_progress_job if is_tech else None,
        "assigned_work_orders": assigned_work_orders if is_tech else [],
        "capacity_summary": capacity_summary if is_tech else None,
    })


@login_required
def choose_org(request):
    memberships = list(selectors.active_memberships(request.user))
    if request.user.is_platform_admin and not memberships:
        return redirect("platform_admin:organizations")
    return render(request, "ui/choose_org.html", {"choices": memberships})


@login_required
@require_POST
def switch_org(request):
    """Selects among the user's OWN active memberships; nothing is granted by the posted value."""
    target = request.POST.get("organization")
    match = next((m for m in selectors.active_memberships(request.user) if str(m.organization_id) == target), None)
    if match is None:
        messages.error(request, "You are not a member of that organization.")
        return redirect("ui:choose_org")
    request.session[selectors.SESSION_KEY] = str(match.organization_id)
    return redirect("ui:home")


@login_required
@require_GET
def search(request):
    """Global search foundation (HTMX partial). Providers are permission-gated and tenant-scoped."""
    q = (request.GET.get("q") or "").strip()
    results = []
    m = request.membership
    if m is not None and len(q) >= 2:
        org = request.organization
        if rbac.has_permission(m, "user.view"):
            for mem in Membership.objects.for_organization(org).filter(
                Q(user__full_name__icontains=q) | Q(user__email__icontains=q)
            ).select_related("user")[:5]:
                results.append({"kind": "User", "label": mem.user.display_name, "sub": mem.user.email,
                                "url": f"/app/users/{mem.pk}/"})
        if rbac.has_permission(m, "role.view"):
            for r in Role.objects.for_organization(org).filter(name__icontains=q)[:5]:
                results.append({"kind": "Role", "label": r.name, "sub": r.description, "url": f"/app/roles/{r.pk}/"})
        if rbac.has_permission_anywhere(m, "work_order.view"):
            from apps.workorders.models import WorkOrder
            for wo in WorkOrder.objects.filter(organization=org).filter(
                Q(order_number__icontains=q)
            )[:5]:
                results.append({"kind": "Work Order", "label": wo.order_number, "sub": str(wo.site or "Work Order"), "url": f"/app/work-orders/{wo.pk}/"})
        if rbac.has_permission_anywhere(m, "asset.view"):
            from apps.assets.models import Asset
            for a in Asset.objects.filter(organization=org).filter(
                Q(asset_tag__icontains=q) | Q(name__icontains=q)
            )[:5]:
                results.append({"kind": "Asset", "label": a.asset_tag or a.name, "sub": a.name, "url": f"/app/assets/{a.pk}/"})
    return render(request, "ui/_search_results.html", {"results": results, "q": q})


def bad_request(request, exception=None):
    if request.path.startswith("/api/"):
        from django.http import JsonResponse
        req_id = getattr(request, "request_id", "-")
        return JsonResponse(
            {
                "success": False,
                "error": {
                    "code": "bad_request",
                    "message": str(exception) if exception else "Bad request.",
                    "details": {},
                },
                "meta": {"request_id": req_id},
            },
            status=400,
        )
    try:
        return render(request, "errors/400.html", status=400)
    except Exception:
        return HttpResponse("Bad request.", status=400)


def _api_error_json(request, code: str, message: str, status: int):
    from django.http import JsonResponse

    req_id = getattr(request, "request_id", "-")
    return JsonResponse(
        {
            "error": {
                "code": code,
                "message": message,
                "details": {},
                "request_id": req_id,
            }
        },
        status=status,
    )


def forbidden(request, exception=None):
    if (request.path or "").startswith("/api/"):
        return _api_error_json(request, "permission_denied", "Permission denied.", 403)
    return render(request, "errors/403.html", status=403)


def not_found(request, exception=None):
    if (request.path or "").startswith("/api/"):
        return _api_error_json(request, "not_found", "Not found.", 404)
    return render(request, "errors/404.html", status=404)


def server_error(request):
    import logging
    import sys
    logger = logging.getLogger("django.request")
    exc_type, exc_value, exc_tb = sys.exc_info()
    if exc_value:
        logger.error("Internal Server Error on %s: %s", request.path, exc_value, exc_info=(exc_type, exc_value, exc_tb))
    if (request.path or "").startswith("/api/"):
        return _api_error_json(
            request,
            "server_error",
            "Server error. Please quote the X-Request-ID header when reporting this.",
            500,
        )
    return HttpResponse("Server error. Please quote the X-Request-ID header when reporting this.", status=500)

