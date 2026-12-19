"""Send AI Assist Hub pushes that are due and tidy up (see assist/dispatch.py).

Run every minute from cron, e.g.:
    * * * * * cd /srv/exi && python manage.py run_assist
"""
from django.core.cache import cache
from django.core.management.base import BaseCommand

from assist import dispatch


class Command(BaseCommand):
    help = 'Send due assist reminders and digests; hourly, refresh contacts and purge.'

    def handle(self, *args, **options):
        sent = dispatch.send_due() + dispatch.send_digests()
        if cache.add('assist:housekeeping', 1, 3600):
            dispatch.housekeeping()
        self.stdout.write(f'Sent {sent} push(es).')
