"""The photo, voice note and video sealed inside a time capsule.

A capsule's memories are uploaded with the ordinary media flow, steps 1 and
2 only (``media/upload-url/`` then the PUT), and the capsule names them by
``media_id``. Nothing about them reaches the recipient until the capsule may
be read, and even then they get a link, never the bucket key:

* **Sealing** (:func:`seal_memories`): each id must be the sender's own
  upload, of the kind it claims, actually in storage and within its limits.
  The media is marked ready, which takes it out of the abandoned-upload sweep
  (see ``media_retention``), and the capsule keeps a small description of it.

* **Revealing** (:func:`reveal_memories`): only once the capsule is unlocked
  (and, with a passcode, opened) does each memory get a ``url``. The URL is a
  capability: it names the capsule and the media and is signed by the server,
  so it plays in an image view, an audio player or a video player without an
  auth header, yet it can't be forged for another capsule's media or minted
  before the capsule opens.

  Signed URLs normally change every time they are minted, which defeats the
  app's image cache. These expire on a fixed grid instead
  (:data:`LINK_BUCKET_SECONDS`): every link minted in the same window is the
  same string, and always valid for at least one more window.

* **Serving** (:class:`CapsuleMemoryView`): checks the signature and that the
  media is still one of that capsule's memories, then redirects to the
  storage's own signed URL (Spaces) or streams the file, with byte ranges so
  iOS can play video from local storage too.
"""

import logging
import mimetypes
import re
import time
import uuid

from django.core import signing
from django.http import FileResponse, HttpResponse, HttpResponseRedirect, StreamingHttpResponse
from django.urls import reverse
from django.utils import timezone
from rest_framework import permissions, serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

logger = logging.getLogger(__name__)

# What a memory may be, and the media types each kind may be uploaded as.
MEMORY_MEDIA_TYPES = {
    "photo": ("image",),
    "voice": ("voice", "audio"),
    "video": ("video",),
}

# Names other clients use for the same kinds.
_KIND_ALIASES = {
    "photo": "photo",
    "image": "photo",
    "picture": "photo",
    "voice": "voice",
    "audio": "voice",
    "voice_note": "voice",
    "video": "video",
}

# One of each: the composer offers a photo, a voice note and a video.
MAX_MEMORIES = len(MEMORY_MEDIA_TYPES)

# Longest recording a memory may claim, in seconds.
MAX_DURATION_SECONDS = 60 * 60

# Signed links expire on this grid; see the module docstring.
LINK_BUCKET_SECONDS = 6 * 60 * 60

_SIGNING_SALT = "chats.capsule-memory"


# ---------------------------------------------------------------------------
# Sealing
# ---------------------------------------------------------------------------

def memory_kind(raw):
    """The canonical kind for ``raw`` (``photo`` / ``voice`` / ``video``), or None."""
    if not isinstance(raw, str):
        return None
    return _KIND_ALIASES.get(raw.strip().lower())


def _duration(value):
    try:
        seconds = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    return max(0, min(seconds, MAX_DURATION_SECONDS))


def seal_memories(user, raw_memories):
    """Checks and describes the memories ``user`` is sealing into a capsule.

    ``raw_memories`` is the request's list: each item a ``media_id`` from the
    upload flow and its ``kind``, with ``duration_seconds`` for a recording
    and an optional base64 ``thumbnail`` for a video. Returns the list to
    store on the capsule. Raises ``serializers.ValidationError`` naming the
    first problem, before anything about the capsule is saved.
    """
    from .direct_upload import UploadProblem, confirm_upload
    from .media_retention import ThumbnailError, clean_thumbnail
    from .models import Media

    if not raw_memories:
        return []
    if not isinstance(raw_memories, (list, tuple)):
        raise serializers.ValidationError({"memories": "Memories must be a list."})
    if len(raw_memories) > MAX_MEMORIES:
        raise serializers.ValidationError(
            {"memories": f"A capsule holds at most {MAX_MEMORIES} memories."}
        )

    wanted = []
    seen_kinds = set()
    seen_ids = set()
    for item in raw_memories:
        if not isinstance(item, dict):
            raise serializers.ValidationError({"memories": "Each memory must be an object."})
        raw_id = str(item.get("media_id") or item.get("id") or "").strip()
        if not raw_id:
            raise serializers.ValidationError(
                {"memories": "Each memory needs the media_id of an upload from media/upload-url/."}
            )
        try:
            media_id = str(uuid.UUID(raw_id))
        except ValueError:
            raise serializers.ValidationError({"memories": "A memory's media_id isn't valid."})
        kind = memory_kind(item.get("kind") or item.get("type"))
        if kind is None:
            raise serializers.ValidationError(
                {"memories": "A memory's kind must be photo, voice or video."}
            )
        if kind in seen_kinds:
            raise serializers.ValidationError({"memories": f"Only one {kind} per capsule."})
        if media_id in seen_ids:
            raise serializers.ValidationError({"memories": "The same upload was attached twice."})
        seen_kinds.add(kind)
        seen_ids.add(media_id)
        wanted.append((media_id, kind, item))

    found = {
        str(m.id): m
        for m in Media.objects.filter(id__in=[w[0] for w in wanted], owner=user)
    }

    sealed = []
    for media_id, kind, item in wanted:
        media = found.get(media_id)
        if media is None:
            raise serializers.ValidationError(
                {"memories": f"The {kind} wasn't found. Upload it again."}
            )
        if media.status == "failed" or media.purged_at is not None:
            raise serializers.ValidationError(
                {"memories": f"The {kind} upload failed or expired. Upload it again."}
            )
        if media.media_type not in MEMORY_MEDIA_TYPES[kind]:
            raise serializers.ValidationError(
                {"memories": f"That upload is a {media.media_type}, not a {kind}."}
            )
        if media.status != "ready":
            # The bytes may have gone straight to the bucket, past every
            # check: make sure they're there and within limits.
            try:
                confirm_upload(media)
            except UploadProblem as problem:
                raise serializers.ValidationError(
                    {"memories": f"The {kind}: {problem.detail}", "code": problem.code}
                )
            media.status = "ready"
            media.completed_at = timezone.now()
            media.save(update_fields=["status", "completed_at"])

        memory = {
            "media_id": str(media.id),
            "kind": kind,
            "media_type": media.media_type,
            "mime_type": media.mime_type,
            "file_name": media.file_name,
            "file_size": media.file_size,
        }
        if kind in ("voice", "video"):
            memory["duration_seconds"] = _duration(item.get("duration_seconds") or item.get("duration"))
        if kind == "video" and item.get("thumbnail"):
            try:
                thumb = clean_thumbnail(item.get("thumbnail"))
            except ThumbnailError:
                # A bad preview costs the preview, not the capsule.
                thumb = ""
            if thumb:
                memory["thumbnail"] = thumb
        sealed.append(memory)
    return sealed


def capsule_openings(data, sender_id):
    """Who has opened a capsule and when: ``{user id: ISO time}``.

    The sender is never in it: looking at your own capsule is not opening
    it. Capsules opened before openings were kept per reader hold a single
    ``opened_by`` / ``opened_at``, which is read as that one opening.
    """
    openings = dict(data.get('openings') or {})
    if not openings and data.get('is_opened') and data.get('opened_by') is not None:
        openings[str(data['opened_by'])] = data.get('opened_at')
    openings.pop(str(sender_id), None)
    return openings


def capsule_opened_state(data, sender_id, viewer_id):
    """``(is_opened, opened_at)`` as ``viewer_id`` should see it.

    A reader sees their own opening; the sender sees the first reader's.
    With no viewer (a broadcast to a whole room) it is not opened, so
    nothing passcode-gated goes out to someone who never gave the passcode.
    """
    openings = capsule_openings(data, sender_id)
    if viewer_id is None or not openings:
        return False, None
    if str(viewer_id) == str(sender_id):
        return True, min((at for at in openings.values() if at), default=None)
    key = str(viewer_id)
    return key in openings, openings.get(key)


def capsule_is_due(data, scheduled_for, now):
    """Whether the unlock moment has come. The clock decides; the stored
    flag only stands in for a capsule with no moment of its own."""
    if scheduled_for:
        return now >= scheduled_for
    return bool(data.get('is_unlocked'))


def memory_kinds(memories):
    """What a capsule holds, without what it is: ``["photo", "voice"]``.

    Safe to show on a sealed capsule; it says a photo is inside, not which.
    """
    return [m.get("kind") for m in memories or [] if isinstance(m, dict) and m.get("kind")]


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------

def _bucket_expiry(now=None):
    """The end of the link window after the current one, as a Unix time."""
    now = int(now if now is not None else time.time())
    return (now // LINK_BUCKET_SECONDS + 2) * LINK_BUCKET_SECONDS


def memory_token(message_id, media_id, now=None):
    return signing.Signer(salt=_SIGNING_SALT).sign_object(
        {"m": str(message_id), "f": str(media_id), "e": _bucket_expiry(now)},
        compress=False,
    )


def read_memory_token(token, now=None):
    """``(message_id, media_id)`` from a token that is genuine and unexpired, else None."""
    try:
        data = signing.Signer(salt=_SIGNING_SALT).unsign_object(token)
    except (signing.BadSignature, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    now = int(now if now is not None else time.time())
    try:
        if int(data.get("e", 0)) <= now:
            return None
    except (TypeError, ValueError):
        return None
    return str(data.get("m")), str(data.get("f"))


def memory_url(message, media_id, request=None, now=None):
    path = reverse(
        "capsule-memory",
        kwargs={
            "chat_id": message.conversation_id,
            "message_id": message.id,
            "media_id": media_id,
        },
    )
    url = f"{path}?t={memory_token(message.id, media_id, now=now)}"
    return request.build_absolute_uri(url) if request is not None else url


def reveal_memories(message, memories, request=None):
    """``memories`` as the reader gets them: each with a signed ``url``.

    Call only once the capsule may be read. A memory whose file has gone
    (purged, deleted) comes back with ``url: None`` and ``available: False``
    so the card can say so rather than show a broken player.
    """
    from .models import Media

    items = [m for m in memories or [] if isinstance(m, dict)]
    ids = [m.get("media_id") for m in items if m.get("media_id")]
    live = set()
    if ids:
        try:
            live = {
                str(pk)
                for pk in Media.objects.filter(
                    id__in=ids, purged_at__isnull=True
                ).exclude(file="").exclude(file__isnull=True).values_list("id", flat=True)
            }
        except Exception:
            logger.exception("capsule %s: could not look up memories", message.pk)
    out = []
    for m in items:
        item = dict(m)
        media_id = str(m.get("media_id") or "")
        if media_id and media_id in live:
            item["url"] = memory_url(message, media_id, request=request)
            item["available"] = True
        else:
            item["url"] = None
            item["available"] = False
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# Serving
# ---------------------------------------------------------------------------

_RANGE = re.compile(r"bytes=(\d*)-(\d*)$")


def _ranged_file_response(request, media):
    """The file, honouring a single ``Range`` header.

    AVPlayer won't play a video from a server that ignores ranges, and
    Django's FileResponse does; this is the local-storage path only (Spaces
    serves ranges itself, behind the redirect).
    """
    content_type = media.mime_type or mimetypes.guess_type(media.file_name)[0] or "application/octet-stream"
    try:
        size = media.file.size
    except Exception:
        size = None
    header = request.headers.get("Range", "")
    match = _RANGE.match(header.strip()) if header and size else None
    if not match:
        response = FileResponse(media.file.open("rb"), content_type=content_type)
        response["Accept-Ranges"] = "bytes"
        return response

    start_s, end_s = match.groups()
    if start_s == "":
        # The last N bytes.
        length = int(end_s or 0)
        start, end = max(0, size - length), size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{size}"
        return response

    handle = media.file.open("rb")
    handle.seek(start)
    remaining = end - start + 1

    def chunks(block=64 * 1024):
        left = remaining
        try:
            while left > 0:
                data = handle.read(min(block, left))
                if not data:
                    break
                left -= len(data)
                yield data
        finally:
            handle.close()

    response = StreamingHttpResponse(chunks(), status=206, content_type=content_type)
    response["Content-Length"] = str(remaining)
    response["Content-Range"] = f"bytes {start}-{end}/{size}"
    response["Accept-Ranges"] = "bytes"
    return response


class CapsuleMemoryView(APIView):
    """
    GET /api/chats/<chat_id>/attachments/time-capsule/<message_id>/memories/<media_id>/?t=<token>

    One memory of an opened capsule. The token is the authorisation (it is
    only minted for someone the capsule has been revealed to), so players
    that can't send headers can still fetch it.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request, chat_id, message_id, media_id):
        import json

        from .models import Media, Message

        token = request.query_params.get("t") or ""
        read = read_memory_token(token)
        if read is None or read != (str(message_id), str(media_id)):
            return Response(
                {"detail": "This link has expired. Open the capsule again.", "code": "link_expired"},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            msg = Message.objects.get(id=message_id, conversation_id=chat_id, message_type="capsule")
        except Message.DoesNotExist:
            return Response({"detail": "Capsule not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            data = json.loads(msg.content)
        except Exception:
            data = {}
        if not isinstance(data, dict) or str(media_id) not in {
            str(m.get("media_id")) for m in data.get("memories") or [] if isinstance(m, dict)
        }:
            # Deleted for everyone, or the capsule was edited since.
            return Response({"detail": "Memory not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            media = Media.objects.get(id=media_id, owner_id=msg.sender_id)
        except Media.DoesNotExist:
            return Response({"detail": "Memory not found."}, status=status.HTTP_404_NOT_FOUND)
        if media.purged_at is not None or not media.file:
            return Response(
                {"detail": "This memory is no longer on the server.", "code": "media_expired"},
                status=status.HTTP_410_GONE,
            )

        storage = media.file.storage
        if getattr(storage, "querystring_auth", False) or hasattr(storage, "presigned_put"):
            # Spaces: the bytes come from the bucket, with its own short-lived
            # signature, and the bucket handles ranges.
            try:
                return HttpResponseRedirect(media.file.url)
            except Exception:
                logger.exception("capsule memory %s: could not sign a storage URL", media.id)
                return Response(
                    {"detail": "Couldn't fetch the memory. Try again."},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
        try:
            return _ranged_file_response(request, media)
        except FileNotFoundError:
            return Response(
                {"detail": "This memory is no longer on the server.", "code": "media_expired"},
                status=status.HTTP_410_GONE,
            )

