"""Messages about an Exi Help post, delivered into the direct chat.

Offering to help, asking for an item, or asking a question about one starts
a conversation. The message goes into the direct chat between the two people
tagged with the post it is about, like a reply to a status does (see
status_replies.py):

* The tag is a **snapshot** taken at send time (``Message.community_post``),
  so the chat still reads right after the post was edited, closed or removed.
* An offer to help is held until the person who asked accepts it: only
  then does it go into the chat (accounts.community.decide_help_responder).
* Neighbours are strangers: a chat opened here starts messages-only, and
  never goes across a block or a "no messages from you" setting.
* Sends are idempotent on ``client_id``, like every other send.
"""

import logging
from types import SimpleNamespace

from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone

logger = logging.getLogger(__name__)

KIND_HELP = "help"
KIND_GIVEAWAY = "giveaway"
PHOTO_LINK_SECONDS = 60 * 60


def snapshot_of(post, kind):
    """What a message keeps of [post] (a community record as stored)."""
    owner = "creator" if kind == KIND_HELP else "host"
    return {
        "kind": kind,
        "post_id": str(post.get("id") or ""),
        "owner_id": post.get(f"{owner}_id"),
        "owner_name": post.get(f"{owner}_name") or "",
        "title": (post.get("title") or "")[:150],
        "photo_path": next(iter(post.get("photos") or []), ""),
    }


def community_post_payload(snapshot, request=None):
    """[snapshot] as clients get it on a message: a link, not a path."""
    if not isinstance(snapshot, dict) or not snapshot.get("post_id"):
        return None
    out = {k: v for k, v in snapshot.items() if k != "photo_path"}
    out["photo_url"] = ""
    if snapshot.get("photo_path"):
        try:
            from exi_chat_backend.media_storage import media_url

            out["photo_url"] = (
                media_url(snapshot["photo_path"], request, expire=PHOTO_LINK_SECONDS) or ""
            )
        except Exception:
            logger.exception("signing a community post photo failed")
    return out


def tag_for_message(ref, conversation):
    """The snapshot for a message sent in [conversation] about the post [ref]
    names, or None to send it untagged.

    Only a post of one of the two people talking can be tagged: the board
    hides posts from people who are blocked, and a tag must not be a way
    around that. A post that is gone costs the message its tag, never the
    message itself.
    """
    if not ref or conversation.type != "direct":
        return None
    from accounts.community import get_giveaway, get_help_offer

    from .models import ConversationParticipant

    kind = ref["kind"]
    find, owner_key = (
        (get_help_offer, "creator_id") if kind == KIND_HELP else (get_giveaway, "host_id")
    )
    post = find(str(ref["post_id"]))
    if not post or not ConversationParticipant.objects.filter(
        conversation=conversation, user_id=post.get(owner_key)
    ).exists():
        return None
    return snapshot_of(post, kind)


def send_about_post(request, recipient, post, kind, text, client_id="", sender=None):
    """Sends [text] to [recipient], tagged with [post], from [sender] (the
    one making [request] unless given: an accepted helper's offer goes into
    the chat when the person who asked accepts it).

    Returns ``(message, None)``, or ``(None, why)`` when they can't be
    messaged.
    """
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

    sender = sender or request.user
    if is_blocked(sender, recipient) or not can_message(sender, recipient):
        return None, "This user does not accept messages from you."

    conversation, _ = open_direct_conversation(sender, recipient, via_exi_id=True)
    refused = guard_message_send(
        request if sender == request.user else SimpleNamespace(user=sender), conversation
    )
    if refused:
        return None, refused.data.get("detail")

    client_id = str(client_id or "").strip()[:64]
    key = f"post-message:{sender.id}:{post['id']}:{client_id}" if client_id else None
    if key and not cache.add(key, _SEND_PENDING, _SEND_IDEMPOTENCY_TTL):
        existing = _await_idempotent_send(key)
        if existing is None:
            return None, "This message is already being sent."
        return existing, None

    try:
        with transaction.atomic():
            message = Message.objects.create(
                conversation=conversation,
                sender=sender,
                content=text,
                message_type="text",
                community_post=snapshot_of(post, kind),
            )
            Conversation.objects.filter(id=conversation.id).update(updated_at=timezone.now())
            ConversationParticipant.objects.filter(conversation=conversation).exclude(
                user=sender
            ).update(unread_count=F("unread_count") + 1, deleted_at=None)
    except Exception:
        if key:
            cache.delete(key)
        raise
    if key:
        cache.set(key, str(message.id), _SEND_IDEMPOTENCY_TTL)
    broadcast_chat_message(conversation.id, message, client_id=client_id)
    return message, None
