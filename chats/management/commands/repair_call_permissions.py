"""Repair chat permissions saved before one "Calls" switch covered video.

The app has a single "Calls" switch and sends only `calls_enabled`. Until
that was mirrored into `video_calls_enabled`, a first-contact (exi ID) chat
whose participant allowed Calls kept video calls refused, because the
chat started with video explicitly off. This command lines video up with
calls for those participants.

Dry run by default; pass --apply to write:
    python manage.py repair_call_permissions
    python manage.py repair_call_permissions --apply
"""
import glob
import json
import os

from django.core.management.base import BaseCommand

from chats.chat_permissions import (
    CHAT_PERMS_DIR,
    get_chat_permissions_record,
    save_chat_permissions_record,
)


class Command(BaseCommand):
    help = 'Turn video calls on wherever a participant allowed calls but video was left off.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply', action='store_true', help='Write the changes (default: dry run).'
        )

    def handle(self, *args, **options):
        apply = options['apply']
        chats = fixed = 0
        for path in sorted(glob.glob(os.path.join(CHAT_PERMS_DIR, '*.json'))):
            conversation_id = os.path.splitext(os.path.basename(path))[0]
            try:
                record = get_chat_permissions_record(conversation_id)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            changed = False
            for entry in (record.get('participants') or {}).values():
                if not isinstance(entry, dict):
                    continue
                if entry.get('calls_enabled') is True and entry.get('video_calls_enabled') is False:
                    entry['video_calls_enabled'] = True
                    changed = True
                    fixed += 1
            if changed:
                chats += 1
                if apply:
                    save_chat_permissions_record(conversation_id, record)
        verb = 'Repaired' if apply else 'Would repair'
        self.stdout.write(f'{verb} {fixed} participant(s) in {chats} chat(s).')
        if not apply and fixed:
            self.stdout.write('Run again with --apply to write the changes.')
