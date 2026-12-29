"""Reopen accounts whose temporary ban is over.

Run every few minutes from cron, e.g.:
    */5 * * * * cd /srv/exi && python manage.py end_expired_bans
"""
from django.core.management.base import BaseCommand

from adminpanel.services import end_expired_bans


class Command(BaseCommand):
    help = "Reopen accounts whose temporary ban is over."

    def handle(self, *args, **options):
        self.stdout.write(f"Ended {end_expired_bans()} ban(s).")
