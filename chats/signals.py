"""Signal handlers for the chats app."""

import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import ConversationParticipant

logger = logging.getLogger(__name__)


@receiver(post_save, sender=ConversationParticipant)
def recheck_media_after_member_left(sender, instance, created, update_fields=None, **kwargs):
    """Someone left (or deleted) a chat: files they were the last to need can go.

    Without this, media waiting only on a person who left would sit on the
    server until the retention cutoff.
    """
    if created or instance.deleted_at is None:
        return
    if update_fields is not None and 'deleted_at' not in update_fields:
        return
    conversation_id = instance.conversation_id

    def _refresh():
        from .media_retention import refresh_purge_schedule
        try:
            refresh_purge_schedule(conversation_id)
        except Exception:
            logger.exception('media retention: refresh after leave failed for %s', conversation_id)

    transaction.on_commit(_refresh)
