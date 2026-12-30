"""Send the announcements that are due.

Run every minute from cron, e.g.:
    * * * * * cd /srv/exi && python manage.py send_announcements

Safe to run twice at once, and after a stop it goes on where it was.
"""
from django.core.management.base import BaseCommand

from adminpanel.services import send_due_announcements


class Command(BaseCommand):
    help = "Send the announcements that are due."

    def handle(self, *args, **options):
        self.stdout.write(f"Sent to {send_due_announcements()} people.")
