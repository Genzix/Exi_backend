"""Close calls stuck in `ringing` / `active` (see chats/call_lifecycle.py).

Run every minute from cron, e.g.:
    * * * * * cd /srv/exi && python manage.py expire_stale_calls
"""
from django.core.management.base import BaseCommand

from chats.call_lifecycle import expire_stale_calls
from chats.call_recordings import sync_recordings


class Command(BaseCommand):
    help = 'Close calls that have been ringing or active with nobody behind them.'

    def handle(self, *args, **options):
        closed = expire_stale_calls()
        self.stdout.write(f'Closed {closed} stale call(s).')
        settled = sync_recordings()
        if settled:
            self.stdout.write(f'Settled {settled} call recording(s).')
