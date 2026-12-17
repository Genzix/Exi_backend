from django.core.management.base import BaseCommand

from integrations.events import deliver_pending


class Command(BaseCommand):
    help = "Retry integration webhooks that are due. Cron: * * * * *"

    def handle(self, **opts):
        sent, failed = deliver_pending()
        self.stdout.write(f'sent {sent}, failed {failed}')
