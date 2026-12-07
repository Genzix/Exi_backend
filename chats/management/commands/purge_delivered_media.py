from django.core.management.base import BaseCommand

from chats.media_retention import (
    delivered_grace,
    retention_days,
    sweep,
)
from accounts.user_preferences import format_file_size


class Command(BaseCommand):
    help = (
        "Deletes chat attachment files the server no longer needs: those every "
        "recipient has saved on their phone (after a grace period), those past "
        "the retention window, and uploads that were never completed. Message "
        "rows stay. Safe to run from cron while the app is live, and to run on "
        "several machines at once."
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true',
                            help='Report what would be deleted without deleting anything.')
        parser.add_argument('--batch-size', type=int, default=200,
                            help='Messages handled per transaction (default 200).')
        parser.add_argument('--max-batches', type=int, default=None,
                            help='Stop after this many batches (default: until done).')

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        prefix = '[DRY-RUN] ' if dry_run else ''
        self.stdout.write(
            f"{prefix}Purging chat media (retention {retention_days()} days, "
            f"grace after delivery {int(delivered_grace().total_seconds())}s)..."
        )
        stats = sweep(
            batch_size=max(1, options['batch_size']),
            max_batches=options['max_batches'],
            dry_run=dry_run,
        )
        line = (
            f"{prefix}Delivered: {stats.delivered}, expired: {stats.expired}, "
            f"abandoned uploads: {stats.abandoned_uploads}, "
            f"freed: {format_file_size(stats.bytes_freed)}, errors: {stats.errors}"
        )
        self.stdout.write(self.style.WARNING(line) if stats.errors else self.style.SUCCESS(line))
