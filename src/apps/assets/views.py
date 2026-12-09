"""M02/M03 HTML views. Same chain as M01: login -> membership -> permission gate -> organization + site-scope
restricted lookup (404) -> permission for the asset's site (403) -> service (validation, transaction, audit)."""
from __future__ import annotations

import csv

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views import View

from apps.core.apiutils import htmx_success
from apps.core.exceptions import DomainError, NotFound, ValidationFailed
from apps.rbac import services as rbac
from apps.sites import selectors as site_selectors
from apps.sites.views import need, or404
from apps.ui.mixins import TenantPermissionMixin

from . import attributes, hierarchy, selectors, services
from .forms import (
    AssetForm,
    CategoryForm,
    ComponentAddForm,
    ComponentEditForm,
    ComponentMoveForm,
    ComponentReplaceForm,
    DocumentForm,
    MeterForm,
    NewChildForm,
    ReadingForm,
)
from .models import Asset, AssetComponent
from .workflow import ACTIVE, ASSET_STATUS, BUTTON_STYLES, OUT_OF_SERVICE, TERMINAL_STATES, UNDER_MAINTENANCE

TABS = [("overview", "Overview"), ("documents", "Documents"), ("meters", "Meters"), ("history", "History"),
        ("hierarchy", "Hierarchy"), ("coverage", "Coverage"), ("labels", "Labels")]


def _asset(request, pk, code=None, *, with_parent: bool = False) -> Asset:
    asset = or404(selectors.get_asset, request.membership, request.organization, pk, with_parent=with_parent)
    if code:
        need(request, code, asset.site_id)
    return asset


def _back(asset, tab):
    return redirect(f"/app/assets/{asset.pk}/?tab={tab}")


class AssetBase(TenantPermissionMixin, View):
    pass


FORM_KEYS = ("asset_tag", "name", "category", "site", "zone", "manufacturer", "model", "serial_number",
             "purchase_date", "commission_date", "owner", "warranty_ref", "description")


def _prefill(request) -> dict:
    """Form values carried in the query string when the category changes (the page reloads so the new category's
    custom attributes appear without losing what was typed)."""
    initial = {k: request.GET[k] for k in request.GET if k in FORM_KEYS}
    attrs = {k[5:]: v for k, v in request.GET.items() if k.startswith("attr_")}
    if attrs:
        initial["attributes"] = attrs
    return initial


def _category_for(request, source):
    """The (active) category named in ``source`` ('category' key) inside the caller's organization, or None."""
    raw = str(source.get("category") or "").strip() if hasattr(source, "get") else ""
    pk = selectors._uuid_or_none(raw)
    if pk is None:
        return None
    return selectors.categories_for(request.organization).filter(pk=pk).first()


# --- list / create / edit --------------------------------------------------------------------------------------


class AssetHierarchyHubView(AssetBase):
    required_permission = "asset.view"

    def get(self, request):
        m, org = request.membership, request.organization
        assets_qs = selectors.assets_for(m, org)

        # Consolidated AssetComponent KPI counts (1 query instead of 3)
        comp_stats = AssetComponent.objects.for_organization(org).aggregate(
            total_components=Count("pk"),
            replaceable_parts=Count("pk", filter=Q(relationship_type="REPLACEABLE_PART")),
            parts_without_num=Count("pk", filter=Q(relationship_type="REPLACEABLE_PART", part_number="")),
        )

        roots = list(
            assets_qs.select_related(None)
            .select_related("site", "category")
            .defer("description", "attributes")
            .filter(parent_link__isnull=True)
            .annotate(child_count=Count("child_links", distinct=True))
            .filter(child_count__gt=0)
            .order_by("asset_tag")
        )
        total_assemblies = len(roots)

        # Selected Root Asset for Tree View
        root_id = (request.GET.get("root") or "").strip()
        if root_id:
            root_pk = selectors._uuid_or_none(root_id)
            selected_root = next((r for r in roots if r.pk == root_pk), None) if root_pk else None
            if selected_root is None and root_pk:
                selected_root = assets_qs.filter(pk=root_pk).first()
        else:
            selected_root = roots[0] if roots else None

        tree = hierarchy.build_tree(selected_root) if selected_root else None
        total_nodes = len(hierarchy.flatten(tree)) if tree else 0
        if tree and total_nodes > 50 and request.GET.get("full") != "1":
            depth_param = request.GET.get("depth")
            threshold = int(depth_param) if (depth_param and depth_param.isdigit()) else (1 if total_nodes > 200 else 2)
            active_ids = {selected_root.pk}
            _mark_lazy_nodes(tree, active_ids=active_ids, threshold_depth=threshold)

        can_manage = rbac.has_permission(m, "asset.hierarchy.manage", selected_root.site_id) if selected_root else False

        return render(request, "assets/hierarchy_hub.html", {
            "total_assemblies": total_assemblies,
            "total_components": comp_stats["total_components"],
            "replaceable_parts": comp_stats["replaceable_parts"],
            "parts_without_num": comp_stats["parts_without_num"],
            "roots": roots,
            "selected_root": selected_root,
            "tree": tree,
            "can_manage": can_manage,
            "can_create": rbac.has_permission_anywhere(m, "asset.create"),
            "total_nodes": total_nodes,
        })


class AssetListView(AssetBase):
    required_permission = "asset.view"

    def get(self, request):
        m, org = request.membership, request.organization
        base_assets = selectors.assets_for(m, org)
        qs = selectors.filter_assets(base_assets.select_related("parent_link__parent"), request.GET)
        # CSV Export Handling
        if request.GET.get("export") == "csv" or request.GET.get("format") == "csv":
            response = HttpResponse(content_type="text/csv; charset=utf-8")
            timestamp = timezone.now().strftime("%Y%m%d_%H%M%S")
            response["Content-Disposition"] = f'attachment; filename="assets_export_{org.slug}_{timestamp}.csv"'

            writer = csv.writer(response)
            writer.writerow([
                "Asset Tag",
                "Name",
                "Category",
                "Site Code",
                "Zone",
                "Status",
                "Manufacturer",
                "Model",
                "Serial Number",
                "Purchase Date",
                "Commission Date",
                "Created At",
            ])
            for asset in qs.select_related("category", "site", "zone"):
                writer.writerow([
                    asset.asset_tag,
                    asset.name,
                    asset.category.name if asset.category else "",
                    asset.site.code if asset.site else "",
                    asset.zone.name if asset.zone else "",
                    asset.get_status_display(),
                    asset.manufacturer or "",
                    asset.model or "",
                    asset.serial_number or "",
                    asset.purchase_date.strftime("%Y-%m-%d") if asset.purchase_date else "",
                    asset.commission_date.strftime("%Y-%m-%d") if asset.commission_date else "",
                    asset.created_at.strftime("%Y-%m-%d %H:%M:%S") if asset.created_at else "",
                ])
            return response

        page = Paginator(qs, 20).get_page(request.GET.get("page"))
        page_items = list(page)
        root_ids = [a.pk for a in page_items if getattr(a, "parent_link", None) is None]
        counts_by_parent = (
            dict(
                AssetComponent.objects.filter(parent_id__in=root_ids)
                .values_list("parent_id")
                .annotate(c=Count("pk"))
            )
            if root_ids
            else {}
        )
        for a in page_items:
            a.child_count = counts_by_parent.get(a.pk, 0)

        is_table_htmx = (
            request.headers.get("HX-Request") == "true"
            and request.headers.get("HX-Target") == "asset-list-card"
        )
        if is_table_htmx:
            kpis = {"total_count": 0, "active_count": 0, "maintenance_count": 0, "out_of_service_count": 0}
            sites = []
            categories = []
        else:
            kpis = base_assets.aggregate(
                total_count=Count("pk"),
                active_count=Count("pk", filter=Q(status=ACTIVE)),
                maintenance_count=Count("pk", filter=Q(status=UNDER_MAINTENANCE)),
                out_of_service_count=Count("pk", filter=Q(status=OUT_OF_SERVICE)),
            )
            sites = site_selectors.sites_for(m, org, "asset.view").order_by("code")
            categories = selectors.categories_for(org)

        return render(request, "assets/list.html", {
            "page": page, "filters": request.GET,
            "sites": sites,
            "categories": categories, "statuses": Asset.Status.choices,
            "can_create": rbac.has_permission_anywhere(m, "asset.create"),
            "can_categories": rbac.has_permission(m, "asset.category.manage"),
            "total_count": kpis["total_count"],
            "active_count": kpis["active_count"],
            "maintenance_count": kpis["maintenance_count"],
            "out_of_service_count": kpis["out_of_service_count"],
        })


class ComponentListView(AssetBase):
    required_permission = "asset.view"

    def get(self, request):
        m, org = request.membership, request.organization
        base_qs = selectors.components_for(m, org)
        qs = selectors.filter_components(base_qs, request.GET)

        # CSV Export Handling
        if request.GET.get("export") == "csv" or request.GET.get("format") == "csv":
            response = HttpResponse(content_type="text/csv; charset=utf-8")
            timestamp = timezone.now().strftime("%Y%m%d_%H%M%S")
            response["Content-Disposition"] = f'attachment; filename="components_export_{org.slug}_{timestamp}.csv"'

            writer = csv.writer(response)
            writer.writerow([
                "Child Asset Tag",
                "Child Name",
                "Category",
                "Parent Asset Tag",
                "Parent Name",
                "Relationship Type",
                "Quantity",
                "Part Number",
                "Site Code",
                "Zone",
                "Manufacturer",
                "Model",
                "Serial Number",
                "Status",
                "Notes",
                "Installed At",
            ])
            for comp in qs.select_related("child", "parent", "child__category", "parent__site", "child__zone"):
                writer.writerow([
                    comp.child.asset_tag,
                    comp.child.name,
                    comp.child.category.name if comp.child.category else "",
                    comp.parent.asset_tag,
                    comp.parent.name,
                    comp.get_relationship_type_display(),
                    comp.quantity,
                    comp.part_number or "",
                    comp.parent.site.code if comp.parent.site else "",
                    comp.child.zone.name if comp.child.zone else "",
                    comp.child.manufacturer or "",
                    comp.child.model or "",
                    comp.child.serial_number or "",
                    comp.child.status,
                    comp.notes or "",
                    comp.created_at.strftime("%Y-%m-%d %H:%M:%S") if comp.created_at else "",
                ])
            return response

        comp_stats = base_qs.aggregate(
            total_items=Count("pk"),
            total_replaceable=Count("pk", filter=Q(relationship_type=AssetComponent.Relationship.REPLACEABLE_PART)),
            missing_parts=Count("pk", filter=Q(part_number__isnull=True) | Q(part_number="")),
        )
        total_items = comp_stats["total_items"]
        total_replaceable = comp_stats["total_replaceable"]
        missing_parts = comp_stats["missing_parts"]

        from apps.assets.health import batch_annotate_assets_health
        from apps.incidents.models import ServiceRequest
        from apps.incidents.workflow import ACTIVE_INCIDENT_STATUSES

        child_pks = base_qs.values_list("child_id", flat=True)
        breakdown_count = ServiceRequest.objects.filter(
            organization=org,
            asset_id__in=child_pks,
            status__in=ACTIVE_INCIDENT_STATUSES,
        ).values("asset_id").distinct().count()

        page = Paginator(qs, 25).get_page(request.GET.get("page"))
        page_items = list(page)
        batch_annotate_assets_health([comp.child for comp in page_items], organization=org)

        return render(request, "assets/component_list.html", {
            "page": page,
            "filters": request.GET,
            "total_items": total_items,
            "total_replaceable": total_replaceable,
            "missing_parts": missing_parts,
            "breakdown_count": breakdown_count,
            "sites": site_selectors.sites_for(m, org, "asset.view").order_by("code"),
            "relationship_types": AssetComponent.Relationship.choices,
            "statuses": Asset.Status.choices,
            "can_create": rbac.has_permission_anywhere(m, "asset.create"),
            "can_manage": rbac.has_permission_anywhere(m, "asset.hierarchy.manage"),
        })


class AssetCreateView(AssetBase):
    required_permission = "asset.create"

    def _sites(self, request):
        return site_selectors.sites_for(request.membership, request.organization, "asset.create")

    def _parent(self, request):
        pid = request.GET.get("parent") or request.POST.get("parent")
        if not pid:
            return None
        parent = _asset(request, pid, "asset.hierarchy.manage")
        if AssetComponent.objects.filter(child=parent).exists():
            raise ValidationFailed(
                f"Cannot create a child under {parent.asset_tag}: It is a child component of another machine. Multi-level nested parent assets are not permitted.",
                code="child_cannot_be_parent",
            )
        return parent

    def _page(self, request, form, parent, rel_form=None, status=200):
        title = f"New component of {parent.asset_tag}" if parent else "Register asset"
        return render(request, "assets/form.html", {
            "title": title, "form": form, "rel_form": rel_form, "parent": parent, "submit": "Register asset",
            "cancel_url": f"/app/assets/{parent.pk}/?tab=hierarchy" if parent else "/app/assets/",
            "crumbs": [("Assets", "/app/assets/"), (title, None)]}, status=status)

    def get(self, request):
        try:
            parent = self._parent(request)
        except DomainError as exc:
            messages.error(request, exc.message)
            pid = request.GET.get("parent")
            if pid:
                return redirect(f"/app/assets/{pid}/?tab=hierarchy")
            return redirect("/app/assets/")

        initial = {}
        if parent:
            initial = {"site": parent.site_id, "zone": parent.zone_id, "category": parent.category_id}
        elif request.GET.get("site"):
            initial["site"] = request.GET["site"]
        initial.update(_prefill(request))
        form = AssetForm(initial=initial, sites=self._sites(request), org=request.organization,
                         category=_category_for(request, initial))
        target = request.headers.get("HX-Target", "")
        is_modal = not target or "modal" in target.lower()
        if request.headers.get("HX-Request") and not parent and is_modal:
            return render(request, "assets/_asset_modal.html", {
                "title": "Register asset", "form": form, "submit": "Register asset",
                "action_url": request.path,
            })
        return self._page(request, form, parent, NewChildForm(parent=parent) if parent else None)

    def post(self, request):
        try:
            parent = self._parent(request)
        except DomainError as exc:
            messages.error(request, exc.message)
            pid = request.POST.get("parent") or request.GET.get("parent")
            if pid:
                return redirect(f"/app/assets/{pid}/?tab=hierarchy")
            return redirect("/app/assets/")
        form = AssetForm(request.POST, sites=self._sites(request), org=request.organization,
                         category=_category_for(request, request.POST))
        rel_form = NewChildForm(request.POST, parent=parent) if parent else None
        if form.is_valid() and (rel_form is None or rel_form.is_valid()):
            d = dict(form.cleaned_data)
            refs = {k: d.pop(k) for k in ("site", "zone", "category", "owner")}
            try:
                with transaction.atomic():
                    asset = services.create_asset(request.organization, actor=request.user, request=request,
                                                  **refs, **d)
                    if parent:
                        hierarchy.add_component(parent, asset, actor=request.user, request=request,
                                                **rel_form.cleaned_data)
            except DomainError as exc:
                if exc.code in ("duplicate_asset_tag", "invalid_asset_tag") or "tag" in exc.message.lower():
                    form.add_error("asset_tag", exc.message)
                elif exc.code == "duplicate_serial_number" or "serial" in exc.message.lower():
                    form.add_error("serial_number", exc.message)
                elif exc.code == "invalid_dates" or "date" in exc.message.lower():
                    form.add_error("commission_date", exc.message)
                elif "name" in exc.message.lower():
                    form.add_error("name", exc.message)
                else:
                    form.add_error(None, exc.message)
            else:
                messages.success(request, f"Asset {asset.asset_tag} registered.")
                if request.headers.get("HX-Request"):
                    return htmx_success({"closeAssetModal": True, "assetSaved": True})
                return redirect("assets:detail", pk=asset.pk)
        if request.headers.get("HX-Request") and not parent:
            return render(request, "assets/_asset_modal.html", {
                "title": "Register asset", "form": form, "submit": "Register asset",
                "action_url": request.path,
            }, status=200)
        return self._page(request, form, parent, rel_form, status=400)


class AssetEditView(AssetBase):
    required_permission = "asset.update"

    def _form(self, request, asset, data=None):
        sites = site_selectors.sites_for(request.membership, request.organization, "asset.update")
        reload = data is None and "category" in request.GET
        category = _category_for(request, data if data is not None else (request.GET if reload else {})) \
            or asset.category
        initial = None if data else {"attributes": asset.attributes if category.pk == asset.category_id else {},
            "asset_tag": asset.asset_tag, "name": asset.name, "category": asset.category_id, "site": asset.site_id,
            "zone": asset.zone_id, "manufacturer": asset.manufacturer, "model": asset.model,
            "serial_number": asset.serial_number, "purchase_date": asset.purchase_date,
            "commission_date": asset.commission_date, "owner": asset.owner_id, "warranty_ref": asset.warranty_ref,
            "description": asset.description}
        if reload:
            initial.update(_prefill(request))
        return AssetForm(data, initial=initial, sites=sites, org=request.organization, creating=False,
                          category=category, asset_pk=asset.pk)

    def _page(self, request, asset, form, status=200):
        return render(request, "assets/form.html", {
            "title": f"Edit {asset.asset_tag}", "form": form, "submit": "Save", "cancel_url": f"/app/assets/{asset.pk}/",
            "crumbs": [("Assets", "/app/assets/"), (asset.asset_tag, f"/app/assets/{asset.pk}/"), ("Edit", None)]},
            status=status)

    def get(self, request, pk):
        asset = _asset(request, pk, "asset.update")
        return self._page(request, asset, self._form(request, asset))

    def post(self, request, pk):
        asset = _asset(request, pk, "asset.update")
        form = self._form(request, asset, request.POST)
        if form.is_valid():
            d = dict(form.cleaned_data)
            refs = {k: d.pop(k) for k in ("site", "zone", "category", "owner")}
            try:
                services.update_asset(asset, actor=request.user, request=request, **refs, **d)
            except DomainError as exc:
                if exc.code in ("duplicate_asset_tag", "invalid_asset_tag") or "tag" in exc.message.lower():
                    form.add_error("asset_tag", exc.message)
                elif exc.code == "duplicate_serial_number" or "serial" in exc.message.lower():
                    form.add_error("serial_number", exc.message)
                elif exc.code == "invalid_dates" or "date" in exc.message.lower():
                    form.add_error("commission_date", exc.message)
                elif "name" in exc.message.lower():
                    form.add_error("name", exc.message)
                else:
                    form.add_error(None, exc.message)
            else:
                messages.success(request, "Asset saved.")
                return redirect("assets:detail", pk=asset.pk)
        return self._page(request, asset, form, status=400)


# --- detail ----------------------------------------------------------------------------------------------------


class AssetStartInspectionView(AssetBase):
    required_permission = "inspection.execute"

    def get(self, request, pk):
        asset = _asset(request, pk)
        need(request, "inspection.execute", asset.site_id)
        if asset.status in TERMINAL_STATES:
            messages.error(request, f"Cannot inspect asset in {asset.status} status.")
            return redirect("assets:detail", pk=asset.pk)

        from apps.checklists.models import ChecklistTemplate

        templates = ChecklistTemplate.objects.for_organization(request.organization).filter(
            status="ACTIVE"
        ).order_by("name")
        return render(request, "assets/start_inspection.html", {
            "asset": asset,
            "templates": templates,
            "terminal": asset.status in TERMINAL_STATES,
        })

    def post(self, request, pk):
        asset = _asset(request, pk)
        need(request, "inspection.execute", asset.site_id)
        if asset.status in TERMINAL_STATES:
            messages.error(request, f"Cannot inspect asset in {asset.status} status.")
            return redirect("assets:detail", pk=asset.pk)

        template_id = request.POST.get("template_id")
        from apps.checklists.models import ChecklistTemplate
        template = ChecklistTemplate.objects.for_organization(request.organization).filter(
            pk=template_id, status="ACTIVE"
        ).first()
        if not template:
            messages.error(request, "Please select an active checklist template.")
            return redirect("assets:start_inspection", pk=asset.pk)

        from apps.checklists import services as checklist_services
        try:
            insp = checklist_services.start_inspection(
                request.organization,
                template=template,
                membership=request.membership,
                actor=request.user,
                asset=asset,
                request=request,
            )
            messages.success(request, f"Started inspection for {asset.asset_tag}.")
            return redirect("checklists:inspection_run", pk=insp.pk)
        except Exception as exc:
            msg = getattr(exc, "message", str(exc))
            messages.error(request, msg)
            return redirect("assets:start_inspection", pk=asset.pk)


class AssetDetailView(AssetBase):
    required_permission = "asset.view"

    def get(self, request, pk):
        asset = _asset(request, pk, with_parent=True)
        m, org = request.membership, request.organization
        tab = request.GET.get("tab", "overview")
        available_tabs = [
            ("overview", "Overview"),
            ("documents", "Documents"),
            ("meters", "Meters"),
            ("history", "History"),
            ("hierarchy", "Hierarchy"),
            ("inspections", "Inspections"),
        ]
        if rbac.catalog.is_registered("contract.view") and rbac.has_permission(m, "contract.view", asset.site_id):
            available_tabs.append(("coverage", "Coverage"))
        available_tabs.append(("labels", "Labels"))

        if tab not in dict(available_tabs):
            tab = "overview"
        can = {
            c.replace(".", "_"): (
                rbac.has_permission(m, c, asset.site_id) if rbac.catalog.is_registered(c) else False
            )
            for c in (
                "asset.update",
                "asset.change_status",
                "asset.history.view",
                "asset.document.manage",
                "asset.meter.record",
                "asset.hierarchy.manage",
                "incident.create",
                "inspection.execute",
            )
        }
        transitions = []
        if can["asset_change_status"]:
            transitions = [{"action": t.action, "label": t.label, "reason": True,
                            "url": f"/app/assets/{asset.pk}/transition/{t.action}/",
                            "style": BUTTON_STYLES.get(t.action, "primary"),
                            "confirm": f"{t.label}: the asset will become {t.target.replace('_', ' ').title()}."
                            if t.target in TERMINAL_STATES else ""}
                           for t in ASSET_STATUS.available(asset.status)]
        ctx = {"asset": asset, "tab": tab, "tabs": available_tabs, "can": can, "transitions": transitions,
               "custom_attributes": attributes.display(asset.category.attribute_definitions, asset.attributes),
               "terminal": asset.status in TERMINAL_STATES, "parent_link": getattr(asset, "parent_link", None)}
        if tab == "overview" and rbac.catalog.is_registered("contract.view") and rbac.has_permission(m, "contract.view", asset.site_id):
            try:
                from apps.contracts import services as contract_services
                ctx["coverage_now"] = [e for e in contract_services.evaluate(org, asset).entries if e.status == "COVERING"]
            except Exception:
                pass
        if tab == "documents":
            ctx["documents"] = selectors.documents_for(org, asset)
            ctx["doc_form"] = DocumentForm()
        elif tab == "meters":
            ctx["meters"] = selectors.meters_for(m, org).filter(asset=asset)
            ctx["meter_form"], ctx["reading_form"] = MeterForm(), ReadingForm()
        elif tab == "history":
            if can["asset_history_view"]:
                ctx["status_history"] = selectors.status_history_for(m, org, asset)
                ctx["location_history"] = selectors.location_history_for(org, asset)
                ctx["change_log"] = selectors.change_log(org, asset)
        elif tab == "hierarchy":
            ctx.update(self._hierarchy_ctx(request, asset, can))
        elif tab == "inspections":
            from apps.checklists.models import Inspection
            ctx["inspections"] = Inspection.objects.for_organization(org).filter(asset=asset).select_related(
                "template", "started_by__user"
            ).order_by("-started_at")
        return render(request, "assets/detail.html", ctx)

    def _hierarchy_ctx(self, request, asset, can):
        ctx = {}
        above = hierarchy.ancestors(asset)
        ctx["ancestors"] = list(reversed(above))
        is_child = getattr(asset, "parent_link", None) is not None
        if can["asset_hierarchy_manage"] and asset.status not in TERMINAL_STATES:
            exclude_ids = {asset.pk, *(a.pk for a in above)}
            base = selectors.asset_choices(request.membership, request.organization, "asset.hierarchy.manage",
                                           site=asset.site)
            parent_ids = AssetComponent.objects.filter(organization=request.organization).values_list("parent_id", flat=True)
            child_ids = AssetComponent.objects.filter(organization=request.organization).values_list("child_id", flat=True)
            if not is_child:
                candidates = base.filter(parent_link__isnull=True).exclude(
                    pk__in=exclude_ids
                ).exclude(id__in=parent_ids).exclude(id__in=child_ids)
                ctx["add_form"] = ComponentAddForm(candidates=candidates, initial={"relationship_type": "COMPONENT", "quantity": 1})
            else:
                link = asset.parent_link
                ctx["edit_link_form"] = ComponentEditForm(initial={
                    "relationship_type": link.relationship_type, "quantity": link.quantity,
                    "part_number": link.part_number, "notes": link.notes})
                below = {n["asset"].pk for n in hierarchy.flatten(hierarchy.build_tree(asset, annotate_health=False))}
                # Only root assets can be candidates for new parent
                ctx["move_form"] = ComponentMoveForm(candidates=base.filter(parent_link__isnull=True).exclude(pk__in=below))

                parent_ancestors = {a.pk for a in hierarchy.ancestors(link.parent)} | {link.parent_id, asset.pk} | below
                replace_candidates = base.filter(parent_link__isnull=True).exclude(pk__in=parent_ancestors).exclude(id__in=parent_ids)
                ctx["replace_form"] = ComponentReplaceForm(candidates=replace_candidates)
        return ctx


def _mark_lazy_nodes(node: dict, active_ids: set, threshold_depth: int = 2):
    """Recursively marks sub-branches as lazy when their depth meets or exceeds threshold_depth,
    unless the node is along the active traversal path of the focused asset."""
    for child in node.get("children", []):
        d = child.get("depth", 1)
        if child.get("children"):
            if d >= threshold_depth and child["asset"].pk not in active_ids:
                child["is_lazy"] = True
            else:
                child["is_lazy"] = False
                _mark_lazy_nodes(child, active_ids, threshold_depth=threshold_depth)


class AssetTreeView(AssetBase):
    required_permission = "asset.view"

    def get(self, request, pk):
        asset = _asset(request, pk)
        can = rbac.has_permission(request.membership, "asset.hierarchy.manage", asset.site_id)

        # 1. On-demand HTMX branch expansion
        if request.GET.get("branch") == "1":
            current_pk = request.GET.get("current")
            current = _asset(request, current_pk) if current_pk else asset
            tree = hierarchy.build_tree(asset)
            children = tree.get("children", [])
            active_ids = {a.pk for a in hierarchy.ancestors(current)} | {current.pk}
            for c in children:
                if c.get("children") and c["asset"].pk not in active_ids:
                    c["is_lazy"] = True
            return render(request, "assets/_tree_branch.html", {
                "children": children,
                "current": current,
                "can_manage": can,
            })

        # 2. Complete or progressive tree root view
        root = hierarchy.root_of(asset)
        tree = hierarchy.build_tree(root)
        total_nodes = len(hierarchy.flatten(tree))

        force_full = request.GET.get("full") == "1"
        if not force_full and total_nodes > 50:
            depth_param = request.GET.get("depth")
            threshold = int(depth_param) if (depth_param and depth_param.isdigit()) else (1 if total_nodes > 200 else 2)
            active_ids = {a.pk for a in hierarchy.ancestors(asset)} | {asset.pk}
            _mark_lazy_nodes(tree, active_ids=active_ids, threshold_depth=threshold)

        return render(request, "assets/_tree.html", {
            "node": tree,
            "current": asset,
            "can_manage": can,
            "total_nodes": total_nodes,
        })


# --- state-changing actions (POST only) -------------------------------------------------------------------------


class AssetStatusView(AssetBase):
    required_permission = "asset.change_status"
    http_method_names = ["post"]

    def post(self, request, pk, action):
        asset = _asset(request, pk, "asset.change_status")
        reason = (request.POST.get("reason") or "").strip()
        if not reason:
            messages.error(request, "A reason is required for a status change.")
            return redirect("assets:detail", pk=asset.pk)
        if any(c.isdigit() for c in reason):
            messages.error(request, "Reason must contain only alphabetical characters and cannot contain numbers.")
            return redirect("assets:detail", pk=asset.pk)
        try:
            services.change_status(asset, action=action, reason=reason,
                                   actor=request.user, request=request)
            messages.success(request, "Status updated.")
        except DomainError as exc:
            messages.error(request, exc.message)
        return redirect("assets:detail", pk=asset.pk)


class DocumentUploadView(AssetBase):
    required_permission = "asset.document.manage"
    http_method_names = ["post"]

    def post(self, request, pk):
        asset = _asset(request, pk, "asset.document.manage")
        form = DocumentForm(request.POST, request.FILES)
        if not form.is_valid():
            error_msg = "Choose a file to upload."
            for field in ["file", "doc_type", "title"]:
                if field in form.errors and form.errors[field]:
                    error_msg = str(form.errors[field][0])
                    break
            else:
                for errs in form.errors.values():
                    if errs:
                        error_msg = str(errs[0])
                        break
            messages.error(request, error_msg)
            return _back(asset, "documents")
        d = form.cleaned_data
        try:
            services.add_document(asset, d["file"], title=d["title"], doc_type=d["doc_type"], actor=request.user,
                                  request=request)
            messages.success(request, "Document uploaded.")
        except (DomainError, ValidationError) as exc:
            msg = exc.message if hasattr(exc, "message") else str(exc.messages[0] if hasattr(exc, "messages") else exc)
            messages.error(request, msg)
        return _back(asset, "documents")


class DocumentRemoveView(AssetBase):
    required_permission = "asset.document.manage"
    http_method_names = ["post"]

    def post(self, request, pk):
        doc = or404(selectors.get_document, request.membership, request.organization, pk)
        need(request, "asset.document.manage", doc.asset.site_id)
        reason = (request.POST.get("reason") or "").strip()
        if any(c.isdigit() for c in reason):
            messages.error(request, "Reason must contain only alphabetical characters and cannot contain numbers.")
            return _back(doc.asset, "documents")
        try:
            services.remove_document(doc, reason=reason, actor=request.user, request=request)
            messages.success(request, "Document removed.")
        except DomainError as exc:
            messages.error(request, exc.message)
        return _back(doc.asset, "documents")


class MeterCreateView(AssetBase):
    required_permission = "asset.update"
    http_method_names = ["post"]

    def post(self, request, pk):
        asset = _asset(request, pk, "asset.update")
        form = MeterForm(request.POST)
        try:
            if not form.is_valid():
                raise DomainError("Enter a meter name and unit.")
            services.create_meter(asset, name=form.cleaned_data["name"], unit=form.cleaned_data["unit"],
                                  actor=request.user, request=request)
            messages.success(request, "Meter added.")
        except DomainError as exc:
            messages.error(request, exc.message)
        return _back(asset, "meters")


class MeterReadingView(AssetBase):
    required_permission = "asset.meter.record"
    http_method_names = ["post"]

    def post(self, request, pk):
        meter = or404(selectors.get_meter, request.membership, request.organization, pk)
        need(request, "asset.meter.record", meter.asset.site_id)
        form = ReadingForm(request.POST)
        try:
            if not form.is_valid():
                raise DomainError("Enter a valid, non-negative reading value.")
            services.record_reading(meter, value=form.cleaned_data["value"], read_at=form.cleaned_data["read_at"],
                                    notes=form.cleaned_data["notes"], actor=request.user, request=request)
            messages.success(request, f"Reading recorded for {meter.name}.")
        except DomainError as exc:
            messages.error(request, exc.message)
        return _back(meter.asset, "meters")


class MeterToggleView(AssetBase):
    required_permission = "asset.update"
    http_method_names = ["post"]

    def post(self, request, pk):
        meter = or404(selectors.get_meter, request.membership, request.organization, pk)
        need(request, "asset.update", meter.asset.site_id)
        try:
            services.set_meter_active(meter, active=request.POST.get("action") == "activate", actor=request.user,
                                      request=request)
            messages.success(request, "Meter updated.")
        except DomainError as exc:
            messages.error(request, exc.message)
        return _back(meter.asset, "meters")


class ComponentAddView(AssetBase):
    required_permission = "asset.hierarchy.manage"
    http_method_names = ["post"]

    def post(self, request, pk):
        asset = _asset(request, pk, "asset.hierarchy.manage")
        base = selectors.asset_choices(request.membership, request.organization, "asset.hierarchy.manage", site=asset.site)
        parent_ids = AssetComponent.objects.filter(organization=request.organization).values_list("parent_id", flat=True)
        child_ids = AssetComponent.objects.filter(organization=request.organization).values_list("child_id", flat=True)
        candidates = base.filter(parent_link__isnull=True).exclude(id__in=parent_ids).exclude(id__in=child_ids).exclude(pk=asset.pk)
        form = ComponentAddForm(request.POST, candidates=candidates)
        try:
            if not form.is_valid():
                raise DomainError("Choose an asset and a valid relationship.")
            d = dict(form.cleaned_data)
            child = d.pop("child")
            hierarchy.add_component(asset, child, actor=request.user, request=request, **d)
            messages.success(request, f"{child.asset_tag} added as a {d['relationship_type'].lower().replace('_', ' ')}.")
        except DomainError as exc:
            messages.error(request, exc.message)
        if request.headers.get("HX-Request"):
            res = HttpResponse(status=204)
            res["HX-Redirect"] = f"/app/assets/{asset.pk}/?tab=hierarchy"
            return res
        return _back(asset, "hierarchy")


def _link(request, pk) -> AssetComponent:
    link = or404(selectors.get_component, request.membership, request.organization, pk)
    need(request, "asset.hierarchy.manage", link.parent.site_id)
    return link


class ComponentEditView(AssetBase):
    required_permission = "asset.hierarchy.manage"
    http_method_names = ["post"]

    def post(self, request, pk):
        link = _link(request, pk)
        initial = {
            "relationship_type": link.relationship_type,
            "quantity": link.quantity,
            "part_number": link.part_number,
            "notes": link.notes,
        }
        form = ComponentEditForm(request.POST, initial=initial)
        try:
            if not form.is_valid():
                raise DomainError("Check the relationship type and quantity.")
            hierarchy.update_component(link, actor=request.user, request=request, **form.cleaned_data)
            messages.success(request, "Relationship updated.")
        except DomainError as exc:
            messages.error(request, exc.message)
        if request.headers.get("HX-Request"):
            res = HttpResponse(status=204)
            res["HX-Redirect"] = f"/app/assets/{link.child.pk}/?tab=hierarchy"
            return res
        return _back(link.child, "hierarchy")


class ComponentMoveView(AssetBase):
    required_permission = "asset.hierarchy.manage"
    http_method_names = ["post"]

    def post(self, request, pk):
        link = _link(request, pk)
        child = link.child
        base = selectors.asset_choices(request.membership, request.organization, "asset.hierarchy.manage", site=link.parent.site)
        candidates = base.filter(parent_link__isnull=True).exclude(pk=child.pk)
        form = ComponentMoveForm(request.POST, candidates=candidates)
        try:
            if not form.is_valid():
                raise DomainError("Choose a valid new parent.")
            hierarchy.move_component(link, form.cleaned_data["parent"], actor=request.user, request=request)
            messages.success(request, f"{child.asset_tag} moved.")
        except DomainError as exc:
            messages.error(request, exc.message)
        if request.headers.get("HX-Request"):
            res = HttpResponse(status=204)
            res["HX-Redirect"] = f"/app/assets/{child.pk}/?tab=hierarchy"
            return res
        return _back(child, "hierarchy")


class ComponentReplaceView(AssetBase):
    required_permission = "asset.hierarchy.manage"
    http_method_names = ["post"]

    def post(self, request, pk):
        link = _link(request, pk)
        child = link.child
        below = {n["asset"].pk for n in hierarchy.flatten(hierarchy.build_tree(child, annotate_health=False))}
        parent_ancestors = {a.pk for a in hierarchy.ancestors(link.parent)} | {link.parent_id, child.pk} | below
        base = selectors.asset_choices(request.membership, request.organization, "asset.hierarchy.manage", site=link.parent.site)
        parent_ids = AssetComponent.objects.filter(organization=request.organization).values_list("parent_id", flat=True)
        candidates = base.filter(parent_link__isnull=True).exclude(pk__in=parent_ancestors).exclude(id__in=parent_ids)
        form = ComponentReplaceForm(request.POST, candidates=candidates)
        try:
            if not form.is_valid():
                raise DomainError("Choose a valid replacement asset.")
            new_child = form.cleaned_data["new_child"]
            hierarchy.replace_component(link, new_child, reason=form.cleaned_data.get("reason", ""),
                                        actor=request.user, request=request)
            messages.success(request, f"{child.asset_tag} replaced by {new_child.asset_tag}.")
            if request.headers.get("HX-Request"):
                res = HttpResponse(status=204)
                res["HX-Redirect"] = f"/app/assets/{new_child.pk}/?tab=hierarchy"
                return res
            return _back(new_child, "hierarchy")
        except DomainError as exc:
            messages.error(request, exc.message)
            if request.headers.get("HX-Request"):
                res = HttpResponse(status=204)
                res["HX-Redirect"] = f"/app/assets/{child.pk}/?tab=hierarchy"
                return res
            return _back(child, "hierarchy")


class ComponentDetailModalView(AssetBase):
    required_permission = "asset.view"

    def get(self, request, pk):
        asset = _asset(request, pk, with_parent=True)
        tree = hierarchy.build_tree(asset)
        ancestors = list(reversed(hierarchy.ancestors(asset)))
        return render(request, "assets/_detail_modal.html", {
            "asset": asset,
            "tree": tree,
            "ancestors": ancestors,
            "parent_link": getattr(asset, "parent_link", None),
            "custom_attributes": attributes.display(asset.category.attribute_definitions, asset.attributes),
            "health": getattr(asset, "_health_info", None),
        })


class ComponentRemoveView(AssetBase):
    required_permission = "asset.hierarchy.manage"
    http_method_names = ["post"]

    def post(self, request, pk):
        link = _link(request, pk)
        child, parent = link.child, link.parent
        try:
            hierarchy.remove_component(link, actor=request.user, request=request)
            messages.success(request, f"{child.asset_tag} detached from {parent.asset_tag}.")
        except DomainError as exc:
            messages.error(request, exc.message)
        back = request.POST.get("next_asset")
        target_asset = child if back == "child" else parent
        if request.headers.get("HX-Request"):
            res = HttpResponse(status=204)
            res["HX-Redirect"] = f"/app/assets/{target_asset.pk}/?tab=hierarchy"
            return res
        return _back(target_asset, "hierarchy")


# --- categories ------------------------------------------------------------------------------------------------


class CategoryView(AssetBase):
    required_permission = "asset.view"

    def get(self, request, form=None):
        return render(request, "assets/categories.html", {
            "categories": selectors.categories_for(request.organization), "form": form or CategoryForm(),
            "can_manage": rbac.has_permission(request.membership, "asset.category.manage")})

    def post(self, request):
        need(request, "asset.category.manage")
        org = request.organization
        form = CategoryForm(request.POST)
        if not form.is_valid():
            messages.error(request, next(iter(form.errors.values()))[0] if form.errors else "Enter a category name.")
            return redirect("assets:categories")
        d = form.cleaned_data
        try:
            if request.POST.get("category"):
                try:
                    cat = site_selectors.scoped_get(selectors.categories_for(org), request.POST["category"],
                                                    "Category")
                except NotFound as exc:
                    raise Http404 from exc
                services.update_category(cat, actor=request.user, request=request, name=d["name"],
                                         description=d["description"], is_active=d["is_active"],
                                         attribute_definitions=d["attribute_text"])
                messages.success(request, "Category saved.")
            else:
                services.create_category(org, name=d["name"], description=d["description"],
                                         attribute_definitions=d["attribute_text"], actor=request.user,
                                         request=request)
                messages.success(request, "Category created.")
        except DomainError as exc:
            messages.error(request, exc.message)
        return redirect("assets:categories")
