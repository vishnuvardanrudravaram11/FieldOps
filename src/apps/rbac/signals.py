"""ORM signal receivers keeping RBAC and tenancy caches synchronized on direct writes."""
from __future__ import annotations

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from . import cache as rbac_cache


@receiver(post_save, sender="rbac.Role", dispatch_uid="rbac_cache_role_save")
@receiver(post_delete, sender="rbac.Role", dispatch_uid="rbac_cache_role_delete")
def _on_role_change(sender, instance, **kwargs):
    rbac_cache.invalidate_org_rbac(getattr(instance, "organization_id", None))


@receiver(post_save, sender="rbac.RolePermission", dispatch_uid="rbac_cache_rp_save")
@receiver(post_delete, sender="rbac.RolePermission", dispatch_uid="rbac_cache_rp_delete")
def _on_role_permission_change(sender, instance, **kwargs):
    role = getattr(instance, "role", None)
    org_id = getattr(role, "organization_id", None)
    if org_id is None and getattr(instance, "role_id", None):
        from .services import role_organization_id

        org_id = role_organization_id(instance.role_id)
    rbac_cache.invalidate_org_rbac(org_id)


@receiver(post_save, sender="rbac.MembershipRole", dispatch_uid="rbac_cache_mr_save")
@receiver(post_delete, sender="rbac.MembershipRole", dispatch_uid="rbac_cache_mr_delete")
def _on_membership_role_change(sender, instance, **kwargs):
    membership = getattr(instance, "membership", None)
    if membership is not None:
        rbac_cache.invalidate_membership(membership)
        return
    if getattr(instance, "membership_id", None):
        from apps.tenancy.selectors import membership_org_user_ids

        row = membership_org_user_ids(instance.membership_id)
        rbac_cache.invalidate_membership_by_id(
            instance.membership_id,
            user_id=row[1] if row else None,
        )


@receiver(post_save, sender="tenancy.Organization", dispatch_uid="tenancy_cache_org_save")
@receiver(post_delete, sender="tenancy.Organization", dispatch_uid="tenancy_cache_org_delete")
def _on_organization_change(sender, instance, **kwargs):
    rbac_cache.invalidate_org_tenancy(getattr(instance, "pk", None))


@receiver(post_save, sender="tenancy.Membership", dispatch_uid="tenancy_cache_mem_save")
@receiver(post_delete, sender="tenancy.Membership", dispatch_uid="tenancy_cache_mem_delete")
def _on_membership_change(sender, instance, **kwargs):
    rbac_cache.invalidate_membership(instance)


@receiver(post_save, sender="portal.PortalAccount", dispatch_uid="portal_cache_account_save")
@receiver(post_delete, sender="portal.PortalAccount", dispatch_uid="portal_cache_account_delete")
def _on_portal_account_change(sender, instance, **kwargs):
    membership_id = getattr(instance, "membership_id", None)
    if membership_id is not None:
        rbac_cache.invalidate_membership_by_id(membership_id)
        return
    rbac_cache.invalidate_org_rbac(getattr(instance, "organization_id", None))
