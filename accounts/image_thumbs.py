"""Small copies of catalogue photos and business logos, for lists.

Product photos are uploaded up to 2048 px and logos up to 1600 px, yet the
home feed and the catalogue strip draw them about 100 points wide. Each stored
image gets one JPEG beside it (`<folder>/thumbs/<name>_<size>.jpg`, the
longest edge at most `size`, aspect kept), made when the image is uploaded or
else the first time it is asked for. Whether it exists is remembered in the
cache, so serializing a catalogue costs no storage round-trips once warm. Any
failure falls back to the original image.
"""

import io
import logging
import os

from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

log = logging.getLogger(__name__)

THUMB_SIZE = 480
_CACHE_SECONDS = 7 * 24 * 3600


def thumb_name(path, size=THUMB_SIZE):
    """Where the thumbnail of the stored file `path` lives."""
    base = os.path.splitext(os.path.basename(path))[0]
    folder = os.path.dirname(path)
    return f"{folder}/thumbs/{base}_{size}.jpg" if folder else f"thumbs/{base}_{size}.jpg"


def _cache_key(name):
    return f"image_thumb:{name}"


def _render(fh, size):
    from PIL import Image, ImageOps

    img = Image.open(fh)
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        # Transparent logos go on white, not black.
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    img.thumbnail((size, size), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=80, optimize=True, progressive=True)
    return out.getvalue()


def ensure_thumb(path, size=THUMB_SIZE, source=None):
    """The stored name of `path`'s thumbnail, making it if needed.

    `source` is the uploaded file `path` was just saved from, to make the
    thumbnail without reading the original back from storage. None when there
    is no path or it can't be read as an image.
    """
    if not path:
        return None
    path = str(path)
    name = thumb_name(path, size)
    known = cache.get(_cache_key(name))
    if known is not None:
        return name if known else None
    try:
        if not default_storage.exists(name):
            if source is not None:
                source.seek(0)
                data = _render(source, size)
                source.seek(0)
            else:
                with default_storage.open(path, "rb") as fh:
                    data = _render(fh, size)
            saved = default_storage.save(name, ContentFile(data))
            if saved != name:
                # Raced with another request that made it first.
                default_storage.delete(saved)
        cache.set(_cache_key(name), True, _CACHE_SECONDS)
        return name
    except Exception:  # a broken upload must never break a catalogue
        log.warning("image thumb failed for %s", path, exc_info=True)
        cache.set(_cache_key(name), False, 3600)
        return None


def thumb_url(request, path, size=THUMB_SIZE):
    """URL of `path`'s thumbnail; "" when there is none to give."""
    name = ensure_thumb(path, size)
    if not name:
        return ""
    try:
        url = default_storage.url(name)
    except Exception:
        return ""
    return request.build_absolute_uri(url) if request else url


def delete_with_thumb(path, size=THUMB_SIZE):
    """Deletes a stored image and its thumbnail. Never raises."""
    if not path:
        return
    for name in (str(path), thumb_name(str(path), size)):
        try:
            default_storage.delete(name)
        except Exception:
            pass
    cache.delete(_cache_key(thumb_name(str(path), size)))
