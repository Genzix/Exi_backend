from django.core.management.base import BaseCommand, CommandError

from integrations.models import IntegrationClient


class Command(BaseCommand):
    help = "Create an integration client (or give an existing one a new key). Prints the key once."

    def add_arguments(self, parser):
        parser.add_argument('name')
        parser.add_argument('--webhook-url', default='')
        parser.add_argument('--rotate', action='store_true', help='New key for an existing client.')

    def handle(self, name, webhook_url, rotate, **opts):
        client = IntegrationClient.objects.filter(name=name).first()
        if client and not rotate:
            raise CommandError(f'"{name}" exists. Use --rotate for a new key.')
        if client is None:
            client = IntegrationClient(name=name)
        if webhook_url:
            client.webhook_url = webhook_url
        key = client.set_new_key()
        client.save()
        self.stdout.write(f'Client:         {client.name}')
        self.stdout.write(f'API key:        {key}')
        self.stdout.write(f'Webhook secret: {client.webhook_secret}')
        self.stdout.write('Store both now: the API key cannot be shown again.')
