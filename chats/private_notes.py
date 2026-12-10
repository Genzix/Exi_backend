"""
Private notes: things only their author sees about a chat, usually pinned to
one message of it ("ask about the invoice", "her new number").

Stored in the database (chats.models.PrivateNote), one row per note, so they
survive redeploys, are safe under several workers, and go when their message
is deleted for everyone. They are never part of a message payload, socket
frame or push; only the notes endpoints read them, and only for their author.

A chat holds at most MAX_PER_CHAT notes on messages, as the app enforces:
notes are the one or two things to remember about a conversation, not a
second thread.
"""

from django.db import transaction

MAX_PER_CHAT = 2
MAX_LENGTH = 5000


class NoteLimitReached(Exception):
    pass


def as_dict(note):
    return {
        "id": str(note.id),
        "message_id": str(note.message_id) if note.message_id else None,
        "content": note.content,
        "created_at": note.created_at.isoformat(),
        "updated_at": note.updated_at.isoformat(),
    }


def _notes(user_id, chat_id):
    from .models import MessageClearance, PrivateNote

    return PrivateNote.objects.filter(user_id=user_id, conversation_id=chat_id).exclude(
        # On a message they deleted for themselves: gone from their thread,
        # so gone from their notes too.
        message_id__in=MessageClearance.objects.filter(
            user_id=user_id, message_hidden=True
        ).values("message_id")
    )


def list_notes(user_id, chat_id):
    """[user_id]'s notes in [chat_id], most recently written first."""
    return [as_dict(n) for n in _notes(user_id, chat_id).order_by("-updated_at")]


def get_note(user_id, chat_id, note_id):
    note = _notes(user_id, chat_id).filter(id=note_id).first()
    return as_dict(note) if note else None


def create_note(user_id, chat_id, content):
    """A note on the chat itself (no message)."""
    from .models import PrivateNote

    note = PrivateNote.objects.create(
        user_id=user_id, conversation_id=chat_id, content=content.strip()
    )
    return as_dict(note)


def set_message_note(user_id, chat_id, message, content):
    """Writes [user_id]'s note on [message]: a new one, or the one already
    there rewritten. Returns (note dict, created). Raises NoteLimitReached
    when it would be a new note and the chat already holds MAX_PER_CHAT.

    The user's notes are locked while counting, so two phones saving at
    once can't both take the last slot.
    """
    from django.contrib.auth import get_user_model
    from .models import PrivateNote

    with transaction.atomic():
        # Serializes this person's note writes (SQLite ignores the lock and
        # serializes every write anyway).
        get_user_model().objects.select_for_update().filter(id=user_id).first()
        note = PrivateNote.objects.filter(user_id=user_id, message=message).first()
        if note is not None:
            note.content = content.strip()
            note.save(update_fields=["content", "updated_at"])
            return as_dict(note), False
        taken = _notes(user_id, chat_id).filter(message__isnull=False).count()
        if taken >= MAX_PER_CHAT:
            raise NoteLimitReached()
        note = PrivateNote.objects.create(
            user_id=user_id,
            conversation_id=chat_id,
            message=message,
            content=content.strip(),
        )
        return as_dict(note), True


def update_note(user_id, chat_id, note_id, content):
    note = _notes(user_id, chat_id).filter(id=note_id).first()
    if note is None:
        return None
    note.content = content.strip()
    note.save(update_fields=["content", "updated_at"])
    return as_dict(note)


def delete_note(user_id, chat_id, note_id=None, message_id=None):
    """Deletes one note, by its id or by its message's. True if one went."""
    from .models import PrivateNote

    notes = PrivateNote.objects.filter(user_id=user_id, conversation_id=chat_id)
    if note_id is not None:
        notes = notes.filter(id=note_id)
    elif message_id is not None:
        notes = notes.filter(message_id=message_id)
    else:
        return False
    deleted, _ = notes.delete()
    return deleted > 0
