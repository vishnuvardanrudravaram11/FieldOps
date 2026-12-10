from axes.signals import user_locked_out
from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from apps.audit import services as audit

from .jwt_revocation import invalidate_user_auth_cache
from .models import User


def _orgs_of(user):
    from apps.tenancy import selectors

    return [m.organization for m in selectors.cached_active_memberships(user)] or [None]


@receiver(user_logged_in)
def on_login(sender, request, user, **kwargs):
    # One row per organization the user belongs to, so each org's audit trail shows its members' sign-ins.
    for org in _orgs_of(user):
        audit.record("auth.login", actor=user, organization=org, target=user, target_repr=user.email,
                     request=request)


@receiver(user_logged_out)
def on_logout(sender, request, user, **kwargs):
    if user is not None:
        for org in _orgs_of(user):
            audit.record("auth.logout", actor=user, organization=org, target=user, target_repr=user.email,
                         request=request)


@receiver(user_locked_out)
def on_lockout(sender, request, username, ip_address, **kwargs):
    audit.record("auth.lockout", metadata={"username": str(username)[:254], "ip": ip_address}, request=request)


@receiver(post_save, sender=User, dispatch_uid="accounts_user_auth_cache_save")
@receiver(post_delete, sender=User, dispatch_uid="accounts_user_auth_cache_delete")
def _on_user_change(sender, instance, **kwargs):
    update_fields = kwargs.get("update_fields")
    if update_fields is not None and frozenset(update_fields) == frozenset({"last_login"}):
        return
    from apps.core import read_cache

    invalidate_user_auth_cache(getattr(instance, "pk", None))
    if read_cache.is_enabled():
        read_cache.bump_global_user_version()
