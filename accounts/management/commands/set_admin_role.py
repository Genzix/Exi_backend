"""Give someone an admin panel role, e.g. the first super admin.

    python manage.py set_admin_role <exi id or phone> super_admin
    python manage.py set_admin_role <exi id or phone> none
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from accounts.admin_auth import ADMIN_DEVICE_ID, why_not_staff
from accounts.admin_roles import ROLES, role_of, set_role
from accounts.models import AdminActivityLog, UserDevice, normalize_phone
from accounts.sessions import end_sessions


class Command(BaseCommand):
    help = "Give someone an admin panel role, or take it away with 'none'."

    def add_arguments(self, parser):
        parser.add_argument("user", help="EXI ID (EXI-XXXXXX.exi) or phone number")
        parser.add_argument("role", choices=[*ROLES, "none"])

    def handle(self, *args, user, role, **options):
        users = get_user_model().objects
        person = (
            users.filter(exi_id__iexact=user).first()
            or users.filter(phone=normalize_phone(user) or None).first()
        )
        if person is None:
            raise CommandError("No such user.")
        new = None if role == "none" else role
        problem = new and why_not_staff(person)
        if problem:
            raise CommandError(problem)
        old = role_of(person)
        set_role(person, new)
        if new is None:
            end_sessions(UserDevice.objects.filter(user=person, device_id=ADMIN_DEVICE_ID))
        AdminActivityLog.objects.create(
            action="other",
            target_user=person,
            target_type="staff",
            target_id=str(person.id),
            summary=f"Changed role of {person.exi_id}: {old or 'none'} → {role} (command line)",
            metadata={"old_role": old, "new_role": new},
        )
        self.stdout.write(self.style.SUCCESS(f"{person.exi_id}: {old or 'none'} -> {role}"))
