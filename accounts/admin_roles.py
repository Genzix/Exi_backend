"""Who may do what in the admin panel.

A role is membership of a Django group (``exi_admin:<role>``), so it needs no
table of its own. Each person holds one role at most. ``is_staff`` and
``is_superuser`` only concern Django's own /admin/ site: neither opens the
admin API.

Holding a role isn't enough either: requests must carry a token from the
admin login (accounts/admin_auth.py), which takes the PIN of anyone who has
set one. The app's ordinary tokens are refused.
"""
from django.contrib.auth.models import Group
from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver
from rest_framework import permissions, status
from rest_framework.response import Response

from .models import TwoStepPin, User

GROUP_PREFIX = "exi_admin:"
ADMIN_CLAIM = "admin_session"

SUPER_ADMIN = "super_admin"

# Strongest first.
ROLES = {
    SUPER_ADMIN: {
        "label": "Super Admin",
        "permissions": (
            "dashboard.view", "analytics.view",
            "users.view", "users.edit", "users.ban", "users.logout",
            "reports.view", "reports.manage",
            "business.verify", "tickets.manage", "audit.view", "staff.manage",
            "settings.manage", "announcements.manage", "pops.manage",
        ),
    },
    "moderator": {
        "label": "Moderator",
        "permissions": (
            "dashboard.view",
            "users.view", "users.edit", "users.ban", "users.logout",
            "reports.view", "reports.manage",
        ),
    },
    "support": {
        "label": "Support",
        "permissions": ("users.view", "users.logout", "tickets.manage"),
    },
    "business_reviewer": {
        "label": "Business Reviewer",
        "permissions": ("business.verify",),
    },
    "analyst": {
        "label": "Analyst",
        # Numbers only: the dashboard shows who reported whom.
        "permissions": ("analytics.view",),
    },
}


def role_of(user):
    """The user's admin role, or None."""
    names = {group.name for group in user.groups.all()}
    return next((role for role in ROLES if GROUP_PREFIX + role in names), None)


def permissions_of(role):
    return ROLES[role]["permissions"] if role in ROLES else ()


def can(user, permission):
    return permission in permissions_of(role_of(user))


@transaction.atomic
def set_role(user, role):
    """Give [user] this role in place of any other; None takes it away."""
    user.groups.remove(*Group.objects.filter(name__startswith=GROUP_PREFIX))
    if role is not None:
        group, _ = Group.objects.get_or_create(name=GROUP_PREFIX + role)
        user.groups.add(group)


@receiver(post_delete, sender=TwoStepPin)
def _no_pin_no_role(sender, instance, **kwargs):
    """Turning the PIN off, or resetting a forgotten one, gives the role up.
    Otherwise whoever got hold of an SMS code could get past the PIN of
    someone who chose to have one."""
    User.groups.through.objects.filter(
        user_id=instance.user_id, group__name__startswith=GROUP_PREFIX
    ).delete()


def refuse_target(actor, target):
    """None when [actor] may act on [target]'s account, else the 403: only a
    super admin may touch the account of someone on the staff."""
    is_staff = target.is_staff or target.is_superuser or role_of(target) is not None
    if is_staff and role_of(actor) != SUPER_ADMIN:
        return Response(
            {"detail": "Only a super admin can do this to a staff account."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


class AdminPermission(permissions.BasePermission):
    """Needs an admin login and the view's ``admin_permission``: one name, or
    a dict of them by HTTP method. None: any role will do."""

    message = "You do not have admin access to this."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        claims = request.auth
        if not hasattr(claims, "get") or claims.get(ADMIN_CLAIM) is not True:
            self.message = "Log in to the admin panel first."
            return False
        role = role_of(user)
        if role is None:
            return False
        # No default: a view that forgets to say what it needs fails loudly.
        needed = view.admin_permission
        if isinstance(needed, dict):
            if request.method not in needed:
                return role == SUPER_ADMIN
            needed = needed[request.method]
        return needed is None or needed in permissions_of(role)
