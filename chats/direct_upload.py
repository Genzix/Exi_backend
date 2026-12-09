"""Media uploads that go straight to object storage.

A phone used to send every file through nginx and Django
(``attachments/send/`` or ``media/<id>/upload/``). Nginx refuses a body over
its ``client_max_body_size`` with a 413 before Django sees it, so a large
photo or any real video failed every time, and retrying couldn't help.

With Spaces configured, ``media/upload-url/`` instead hands out a pre-signed
PUT to the bucket. The bytes go phone → Spaces, and the API server only
handles two small JSON requests. Nothing about the body size is nginx's
business any more, and a slow upload no longer ties up a Django worker.

The bucket can't run our checks, so ``media/complete/`` does them before a
message points at the file: the object must exist and be within both the
size the phone declared and the limit for its type. One that isn't is
deleted, so nothing too large stays in the bucket.

Without Spaces (local development, tests) the token upload through
``media/<id>/upload/`` stays in use, and the same checks apply to it.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from rest_framework import status

logger = logging.getLogger(__name__)


def media_storage():
    from .models import Media

    return Media._meta.get_field('file').storage


def direct_expire_seconds():
    return int(getattr(settings, 'MEDIA_DIRECT_UPLOAD_EXPIRE_SECONDS', 3600))


def direct_uploads_enabled(storage=None):
    if not getattr(settings, 'MEDIA_DIRECT_UPLOADS', True):
        return False
    storage = storage or media_storage()
    return callable(getattr(storage, 'presigned_put', None))


def reserve_direct_upload(media, storage=None):
    """Points ``media`` at an object key and returns where to PUT its bytes.

    The key carries the media id, so two files with the same name never
    collide and no HEAD request is needed to find a free name. Returns the
    fields to add to the upload-url answer.
    """
    storage = storage or media_storage()
    field = media._meta.get_field('file')
    name = field.generate_filename(media, f'{media.id.hex}_{media.file_name}')
    expire = direct_expire_seconds()
    url, headers = storage.presigned_put(name, content_type=media.mime_type, expire=expire)

    media.file.name = name
    media.expires_at = timezone.now() + timedelta(seconds=expire)
    media.save(update_fields=['file', 'expires_at'])
    return {
        'upload_url': url,
        'method': 'PUT',
        # Raw bytes as the body, not a form: a pre-signed PUT stores the
        # body as the object.
        'upload_mode': 'direct',
        'headers': headers,
        'expires_in': expire,
        'expires_at': media.expires_at,
    }


class UploadProblem(Exception):
    def __init__(self, detail, code, http_status=status.HTTP_400_BAD_REQUEST):
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.http_status = http_status

    def as_response_data(self):
        return {'detail': self.detail, 'code': self.code}


def confirm_upload(media):
    """Checks ``media``'s bytes are in storage and within its limits.

    Updates ``file_size`` to what is really stored. Raises UploadProblem
    when the file isn't there yet (409: upload, then complete again), when
    it's too large (413, and the object is deleted), or when storage can't
    be asked (503: try again).
    """
    from .serializers import MEDIA_MAX_FILE_SIZES

    if not media.file:
        raise UploadProblem(
            'File not uploaded yet. Upload to upload_url first.',
            'not_uploaded',
            status.HTTP_409_CONFLICT,
        )
    storage = media.file.storage
    name = media.file.name
    try:
        actual = storage.size(name)
    except FileNotFoundError:
        raise UploadProblem(
            'File not uploaded yet. Upload to upload_url first.',
            'not_uploaded',
            status.HTTP_409_CONFLICT,
        )
    except Exception:
        logger.exception('Could not check upload %s in storage', media.id)
        raise UploadProblem(
            'Could not confirm the upload. Try again.',
            'storage_unavailable',
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    limit = MEDIA_MAX_FILE_SIZES.get(media.media_type)
    if actual > media.file_size or (limit is not None and actual > limit):
        try:
            storage.delete(name)
        except Exception:
            logger.exception('Could not delete oversized upload %s', media.id)
        media.file = None
        media.status = 'failed'
        media.save(update_fields=['file', 'status'])
        cap = min(media.file_size, limit) if limit is not None else media.file_size
        raise UploadProblem(
            f'File is larger than allowed ({cap // (1024 * 1024) or 1} MB).',
            'file_too_large',
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )

    if actual != media.file_size:
        media.file_size = actual
        media.save(update_fields=['file_size'])
    return actual
