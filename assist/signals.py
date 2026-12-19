import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from chats.models import Call

logger = logging.getLogger(__name__)


@receiver(post_save, sender=Call)
def call_changed(sender, instance, created, update_fields=None, **kwargs):
    if instance.is_group or not instance.callee_id:
        return
    if not created and update_fields is not None and 'status' not in update_fields:
        return
    call_id = instance.pk

    def _later():
        from . import relationships

        try:
            relationships.on_call(call_id)
        except Exception:  # A reminder card must never break a call.
            logger.exception('assist: call %s not looked at', call_id)

    transaction.on_commit(_later)
