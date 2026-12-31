"""Replies to a status, delivered into the direct chat with its poster.

Someone watching a status types a reply (or taps the heart): it lands in the
direct chat between the two of them as an ordinary message, quoting the
status it answers. Like WhatsApp and Instagram:

* The chat is opened for the replier if it doesn't exist yet (or they had
  deleted it), with the same permission set-up as "start chat".
* The quote is a **snapshot** taken at send time (``Message.status_reply``):
  kind, words, background colour, the inline thumbnail and where its preview
  is stored. A status lives 24 hours; the reply lives as long as the chat,
  so the quote must not depend on the status still being there.
* While the status is live, the quote carries a freshly signed link to its
  preview (the bucket is private, links expire). Once it has expired the
  link goes and the quote keeps only the tiny inline thumbnail.
* Only someone who may see the status may reply to it, never the poster
  themselves, and never across a block or a "no messages from you" setting.
* Sends are idempotent on ``client_id``, like ``SendMessageView``, so a
  retry on a flaky network never posts the reply twice.
"""

import logging
from datetime import datetime

from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

logger = logging.getLogger(__name__)

# What a reply may say; the quote keeps this much of the status's words.
MAX_REPLY_LENGTH = 4000
# The longest emoji (families, flags) are about a dozen characters.
MAX_REACTION_LENGTH = 16
MAX_QUOTED_TEXT = 200
# The inline thumbnail is ~1 KB; anything far larger isn't one.
MAX_THUMBNAIL_CHARS = 8000
# A link to the preview lasts this long; the client asks again when it needs.
PREVIEW_LINK_SECONDS = 60 * 60

# Kinds of reply. A reaction is the heart on the status, sent as its emoji.
KIND_TEXT = "text"
KIND_REACTION = "reaction"


def _looks_like_emoji(text):
    return (
        len(text) <= MAX_REACTION_LENGTH
        and not text.isascii()
        # ℹ counts as a letter.
        and not any(c.isspace() or (c.isalpha() and c != "ℹ") for c in text)
    )


def snapshot_of(status_data):
    """What a reply keeps of [status_data] (a status as stored)."""
    stype = str(status_data.get("status_type") or "text").lower()
    words = (
        status_data.get("text_content") or status_data.get("caption") or ""
    ).strip()
    thumbnail = status_data.get("thumbnail") or ""
    if len(thumbnail) > MAX_THUMBNAIL_CHARS:
        thumbnail = ""
    preview_path = status_data.get("preview_path") or (
        status_data.get("media_path") if stype == "photo" else ""
    )
    owner = status_data.get("user") if isinstance(status_data.get("user"), dict) else {}
    return {
        "status_id": str(status_data.get("id") or ""),
        "owner_id": status_data.get("user_id"),
        "owner_name": owner.get("display_name") or owner.get("username") or "",
        "status_type": stype,
        "text": words[:MAX_QUOTED_TEXT],
        "background_color": status_data.get("background_color") or "",
        "thumbnail": thumbnail,
        "preview_path": preview_path or "",
        "created_at": status_data.get("created_at") or "",
        "expires_at": status_data.get("expires_at") or "",
    }


def _is_expired(expires_at):
    if not expires_at:
        return False
    try:
        when = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if timezone.is_naive(when):
        when = timezone.make_aware(when)
    return when <= timezone.now()


def status_reply_payload(snapshot, request=None):
    """[snapshot] as clients get it on a message: no storage path, and a
    signed preview link only while the status is still up."""
    if not isinstance(snapshot, dict) or not snapshot.get("status_id"):
        return None
    expired = _is_expired(snapshot.get("expires_at"))
    preview_url = ""
    path = snapshot.get("preview_path")
    if path and not expired:
        try:
            from exi_chat_backend.media_storage import media_url
            preview_url = media_url(path, request, expire=PREVIEW_LINK_SECONDS)
        except Exception:
            logger.exception("signing a status reply preview failed")
    return {
        "status_id": snapshot.get("status_id"),
        "owner_id": snapshot.get("owner_id"),
        "owner_name": snapshot.get("owner_name") or "",
        "status_type": snapshot.get("status_type") or "text",
        "text": snapshot.get("text") or "",
        "background_color": snapshot.get("background_color") or "",
        "thumbnail": snapshot.get("thumbnail") or "",
        "preview_url": preview_url,
        "created_at": snapshot.get("created_at") or "",
        "expires_at": snapshot.get("expires_at") or "",
        "is_expired": expired,
    }


class StatusReplyView(APIView):
    """
    POST /api/status/<status_id>/reply/

    Body: ``{"text": "...", "kind": "text" | "reaction", "client_id": "..."}``
    (``content`` is accepted for ``text``). A reaction with no text sends ❤️.
    It also shows next to the person's name in the status's viewer list, where
    a new one takes the place of the last.

    Answers ``{"chat_id", "message", "created"}``: the direct chat the reply
    went into and the message as saved, so the app can open the chat or
    drop the message into it without another round trip.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, status_id):
        from django.contrib.auth import get_user_model

        from accounts.user_preferences import (
            can_view_status,
            get_status_by_id,
            set_status_reaction,
        )
        from accounts.utils import can_message

        from .models import Conversation, ConversationParticipant, Message
        from .utils import broadcast_chat_message, is_blocked
        from .views import (
            _SEND_IDEMPOTENCY_TTL,
            _SEND_PENDING,
            _await_idempotent_send,
            guard_message_send,
            open_direct_conversation,
        )

        data = request.data
        kind = str(data.get("kind") or KIND_TEXT).lower().strip()
        if kind not in (KIND_TEXT, KIND_REACTION):
            kind = KIND_TEXT
        text = str(data.get("text") or data.get("content") or "").strip()
        if kind == KIND_REACTION and not text:
            text = "❤️"
        if not text:
            return Response({"detail": "Write a reply first."}, status=status.HTTP_400_BAD_REQUEST)
        if kind == KIND_REACTION and not _looks_like_emoji(text):
            return Response({"detail": "React with an emoji."}, status=status.HTTP_400_BAD_REQUEST)
        if len(text) > MAX_REPLY_LENGTH:
            return Response({"detail": "That reply is too long."}, status=status.HTTP_400_BAD_REQUEST)
        client_id = str(data.get("client_id") or request.headers.get("Idempotency-Key") or "").strip()[:64]

        status_data, owner_uid = get_status_by_id(status_id)
        if not status_data:
            return Response({"detail": "This status is no longer available."}, status=status.HTTP_404_NOT_FOUND)

        User = get_user_model()
        owner = User.objects.filter(id=int(owner_uid), is_active=True).first()
        if owner is None:
            return Response({"detail": "This status is no longer available."}, status=status.HTTP_404_NOT_FOUND)
        if owner.id == request.user.id:
            return Response({"detail": "You can't reply to your own status."}, status=status.HTTP_400_BAD_REQUEST)
        # Not allowed to see it: answered as if it weren't there, so a reply
        # can't be used to probe someone's status audience.
        if not can_view_status(owner, request.user, status_data):
            return Response({"detail": "This status is no longer available."}, status=status.HTTP_404_NOT_FOUND)
        if is_blocked(request.user, owner) or not can_message(request.user, owner):
            return Response(
                {"detail": "This user does not accept messages from you."},
                status=status.HTTP_403_FORBIDDEN,
            )

        conversation, _ = open_direct_conversation(request.user, owner)
        blocked_response = guard_message_send(request, conversation)
        if blocked_response:
            return blocked_response

        idem_key = (
            f"status-reply:{request.user.id}:{status_id}:{client_id}" if client_id else None
        )
        if idem_key and not cache.add(idem_key, _SEND_PENDING, _SEND_IDEMPOTENCY_TTL):
            existing = _await_idempotent_send(idem_key)
            if existing is not None:
                return self._answer(request, existing, client_id, created=False)
            return Response(
                {"detail": "This reply is already being sent.", "retryable": True},
                status=status.HTTP_409_CONFLICT,
            )

        try:
            with transaction.atomic():
                msg = Message.objects.create(
                    conversation=conversation,
                    sender=request.user,
                    content=text,
                    message_type="text",
                    status_reply=snapshot_of(status_data),
                )
                Conversation.objects.filter(id=conversation.id).update(updated_at=timezone.now())
                ConversationParticipant.objects.filter(conversation=conversation).exclude(
                    user=request.user
                ).update(unread_count=F("unread_count") + 1, deleted_at=None)
        except Exception:
            if idem_key:
                cache.delete(idem_key)
            raise

        if idem_key:
            cache.set(idem_key, str(msg.id), _SEND_IDEMPOTENCY_TTL)

        if kind == KIND_REACTION:
            set_status_reaction(status_id, request.user, text, request=request)
        broadcast_chat_message(conversation.id, msg, client_id=client_id)
        return self._answer(request, msg, client_id, created=True)

    @staticmethod
    def _answer(request, msg, client_id, created):
        from .views import _send_response

        message = _send_response(request, msg, client_id, status.HTTP_200_OK).data
        return Response(
            {"chat_id": str(msg.conversation_id), "message": message, "created": created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class StatusReactionView(APIView):
    """DELETE /api/status/<status_id>/reaction/ — takes my reaction out of the
    status's viewer list. The chat message it sent stays, like any other."""

    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, status_id):
        from accounts.user_preferences import set_status_reaction

        set_status_reaction(status_id, request.user, "")
        return Response(status=status.HTTP_204_NO_CONTENT)
