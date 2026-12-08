from django.conf import settings
from django.db.models.signals import post_save
from django.dispatch import receiver


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def make_avatar_thumb(sender, instance, update_fields=None, **kwargs):
    """A new profile photo gets its list-sized copy right away, so the first
    chat list to show it doesn't have to wait for it."""
    if update_fields is not None and "profile_photo" not in update_fields:
        return
    if not instance.profile_photo:
        return
    from .avatar_thumbs import ensure_thumb

    ensure_thumb(instance.profile_photo)
