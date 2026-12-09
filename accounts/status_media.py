"""Previews for photo statuses, made once when the photo is posted.

A viewer opening a status used to download the full photo before anything
showed: a black screen and a spinner on a slow connection. Now each photo
status carries:

* ``thumbnail`` — a ~1 KB base64 JPEG, a few dozen pixels across, inline in
  the status JSON. The app draws it (blurred) the instant the status opens,
  with no network at all.
* ``preview_url`` — a ~640 px JPEG (tens of KB) the tray and the viewer show
  while the full photo is still on its way.
* ``width`` / ``height`` — the photo's real shape, so the viewer can lay it
  out before a byte of it has arrived.

Best effort: a photo Pillow can't read still posts, just without previews.
"""

import base64
import io
import logging
import os

logger = logging.getLogger(__name__)

THUMBNAIL_EDGE = 32
THUMBNAIL_QUALITY = 55
PREVIEW_EDGE = 640
PREVIEW_QUALITY = 74


def _jpeg(image, edge, quality):
    copy = image.copy()
    copy.thumbnail((edge, edge))
    out = io.BytesIO()
    copy.save(out, format="JPEG", quality=quality, optimize=True, progressive=edge > 64)
    return out.getvalue()


def make_previews(media_file):
    """``(thumbnail_b64, preview_jpeg_bytes, width, height)`` for an uploaded
    photo, or ``None`` when it can't be read as an image.

    The file is rewound afterwards so it can still be saved as it came.
    """
    try:
        from PIL import Image, ImageOps
    except ImportError:  # pragma: no cover - Pillow is in requirements.txt
        return None
    try:
        media_file.seek(0)
        with Image.open(media_file) as raw:
            image = ImageOps.exif_transpose(raw)
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            width, height = image.size
            thumb = base64.b64encode(_jpeg(image, THUMBNAIL_EDGE, THUMBNAIL_QUALITY)).decode("ascii")
            preview = _jpeg(image, PREVIEW_EDGE, PREVIEW_QUALITY) if max(width, height) > PREVIEW_EDGE else None
        return thumb, preview, width, height
    except Exception as e:
        logger.info("status preview skipped: %s", e)
        return None
    finally:
        try:
            media_file.seek(0)
        except Exception:
            pass


def save_preview(preview_bytes, original_path):
    """Stores [preview_bytes] next to the original; returns its storage path."""
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage

    root, _ = os.path.splitext(original_path)
    return default_storage.save(f"{root}_preview.jpg", ContentFile(preview_bytes))
