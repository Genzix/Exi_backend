"""Helpers for building URLs to files kept in the default media storage.

With DigitalOcean Spaces (private bucket) every URL is a signed, time-limited
link, so store the storage *path* and build the URL when it is served, instead
of saving the URL itself.
"""

from django.conf import settings
from django.core.files.storage import default_storage


def media_url(name, request=None, expire=None):
    """Return a URL for a stored file name, or "" when there is none.

    ``expire`` (seconds) overrides the signed-URL lifetime on S3 storage and is
    ignored by local file storage.
    """
    if not name:
        return ""
    name = str(name)
    try:
        if expire and getattr(settings, "USE_S3_MEDIA", False):
            url = default_storage.url(name, expire=expire)
        else:
            url = default_storage.url(name)
    except Exception:
        return ""
    # build_absolute_uri leaves absolute (Spaces/CDN) URLs unchanged.
    return request.build_absolute_uri(url) if request else url


def file_field_url(field_file, request=None, expire=None):
    """Like media_url, for a FileField/ImageField value."""
    if not field_file:
        return ""
    return media_url(getattr(field_file, "name", ""), request=request, expire=expire)
