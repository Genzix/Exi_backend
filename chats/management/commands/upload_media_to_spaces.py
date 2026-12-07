"""Copy files from the local MEDIA_ROOT folder into the configured media storage.

Run once after switching to DigitalOcean Spaces so files uploaded before the
switch (profile photos, chat media, attachments, ...) stay reachable. Database
rows store relative paths, so the same paths are kept in the bucket.

    python manage.py upload_media_to_spaces            # upload missing files
    python manage.py upload_media_to_spaces --dry-run  # only list them
"""

import os

from django.conf import settings
from django.core.files import File
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Upload local media/ files to DigitalOcean Spaces (skips files already there)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="List files without uploading.")
        parser.add_argument("--skip", nargs="*", default=["cache"], help="Top-level folders to skip.")

    def handle(self, *args, dry_run=False, skip=None, **options):
        if not getattr(settings, "USE_S3_MEDIA", False):
            raise CommandError("DO_SPACES_BUCKET is not set; media storage is still the local disk.")

        root = settings.MEDIA_ROOT
        if not os.path.isdir(root):
            self.stdout.write("No local media folder; nothing to upload.")
            return

        skip = set(skip or [])
        uploaded = existing = failed = 0
        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = os.path.relpath(dirpath, root)
            if rel_dir == ".":
                dirnames[:] = [d for d in dirnames if d not in skip]
            for fname in filenames:
                local_path = os.path.join(dirpath, fname)
                name = os.path.relpath(local_path, root).replace(os.sep, "/")
                try:
                    if default_storage.exists(name):
                        existing += 1
                        continue
                    if dry_run:
                        self.stdout.write(f"would upload {name}")
                        uploaded += 1
                        continue
                    with open(local_path, "rb") as fh:
                        saved = default_storage.save(name, File(fh, name=fname))
                    if saved != name:
                        self.stderr.write(f"warning: {name} was stored as {saved}")
                    uploaded += 1
                except Exception as exc:  # keep going; report at the end
                    failed += 1
                    self.stderr.write(f"failed {name}: {exc}")

        verb = "to upload" if dry_run else "uploaded"
        self.stdout.write(self.style.SUCCESS(
            f"{uploaded} {verb}, {existing} already in bucket, {failed} failed."
        ))
