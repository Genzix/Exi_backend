"""Put accounts that look like spammers in the moderators' queue.

Run every few minutes from cron, e.g.:
    */10 * * * * cd /srv/exi && python manage.py flag_suspicious_accounts
"""
from django.core.management.base import BaseCommand

from adminpanel.services import flag_suspicious_accounts


class Command(BaseCommand):
    help = "Flag accounts that look like spammers, for moderators to check."

    def handle(self, *args, **options):
        self.stdout.write(f"Flagged {flag_suspicious_accounts()} new account(s).")
