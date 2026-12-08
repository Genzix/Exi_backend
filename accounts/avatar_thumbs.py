"""Small square copies of profile photos, for lists.

Chat rows, group clusters and member lists draw faces 30-60 points wide, yet
the original upload can be several megabytes. Each photo gets one 256 px JPEG
beside it (`profile_photos/thumbs/<name>_256.jpg`), made the first time it is
asked for (and eagerly when a photo is saved, see `signals.py`). Whether it
exists is remembered in the cache, so serializing a list costs no storage
round-trips once warm. Any failure falls back to the original photo's URL.
"""

import io
import logging
import os

from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

log = logging.getLogger(__name__)

THUMB_SIZE = 256
_CACHE_SECONDS = 7 * 24 * 3600


def thumb_name(photo_name, size=THUMB_SIZE):
    """Where the thumbnail of the stored file `photo_name` lives."""
    base = os.path.splitext(os.path.basename(photo_name))[0]
    folder = os.path.dirname(photo_name) or "profile_photos"
    return f"{folder}/thumbs/{base}_{size}.jpg"


def _cache_key(name):
    return f"avatar_thumb:{name}"


def ensure_thumb(photo_field, size=THUMB_SIZE):
    """The stored name of `photo_field`'s thumbnail, making it if needed.
    None when there is no photo or it can't be read as an image."""
    if not photo_field or not getattr(photo_field, "name", None):
        return None
    name = thumb_name(photo_field.name, size)
    known = cache.get(_cache_key(name))
    if known is not None:
        return name if known else None
    try:
        if not default_storage.exists(name):
            from PIL import Image, ImageOps

            with photo_field.storage.open(photo_field.name, "rb") as fh:
                img = Image.open(fh)
                img = ImageOps.exif_transpose(img)
                img = ImageOps.fit(img.convert("RGB"), (size, size), Image.LANCZOS)
            out = io.BytesIO()
            img.save(out, "JPEG", quality=82, optimize=True, progressive=True)
            saved = default_storage.save(name, ContentFile(out.getvalue()))
            if saved != name:
                # Raced with another request that made it first.
                default_storage.delete(saved)
        cache.set(_cache_key(name), True, _CACHE_SECONDS)
        return name
    except Exception:  # a broken upload must never break a chat list
        log.warning("avatar thumb failed for %s", photo_field.name, exc_info=True)
        cache.set(_cache_key(name), False, 3600)
        return None


def thumb_url(photo_field, request=None, size=THUMB_SIZE):
    """URL of `photo_field`'s thumbnail, else of the photo itself."""
    if not photo_field:
        return None
    name = ensure_thumb(photo_field, size)
    url = default_storage.url(name) if name else photo_field.url
    return request.build_absolute_uri(url) if request else url
