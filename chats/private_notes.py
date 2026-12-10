"""
Private Notes for a specific chat.

Notes are stored per-user in a JSON file (no DB migration needed):
  data/private_notes/<user_id>.json

Schema:
{
    "<chat_id>": [
        {
            "id": "uuid",
            "content": "...",
            "created_at": "ISO",
            "updated_at": "ISO"
        },
        ...
    ]
}

Notes are private — only the author can read/edit/delete them.
They are never sent over WebSocket or visible to other participants.
"""

import json
import os
import uuid
from datetime import datetime, timezone

NOTES_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data",
    "private_notes",
)


def _notes_path(user_id):
    return os.path.join(NOTES_DIR, f"{user_id}.json")


def _load(user_id):
    path = _notes_path(user_id)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _save(user_id, data):
    os.makedirs(NOTES_DIR, exist_ok=True)
    path = _notes_path(user_id)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _now():
    return datetime.now(timezone.utc).isoformat()


# ── Public helpers ────────────────────────────────────────────────────────────

def list_notes(user_id, chat_id):
    """Return all notes for [user_id] in [chat_id], newest first."""
    data = _load(user_id)
    notes = data.get(str(chat_id), [])
    return sorted(notes, key=lambda n: n.get("created_at", ""), reverse=True)


def create_note(user_id, chat_id, content):
    """Create a new private note. Returns the note dict."""
    data = _load(user_id)
    key = str(chat_id)
    notes = data.get(key, [])
    note = {
        "id": str(uuid.uuid4()),
        "content": content.strip(),
        "created_at": _now(),
        "updated_at": _now(),
    }
    notes.append(note)
    data[key] = notes
    _save(user_id, data)
    return note


def update_note(user_id, chat_id, note_id, content):
    """Update an existing note. Returns updated note or None if not found."""
    data = _load(user_id)
    key = str(chat_id)
    notes = data.get(key, [])
    for note in notes:
        if note["id"] == note_id:
            note["content"] = content.strip()
            note["updated_at"] = _now()
            data[key] = notes
            _save(user_id, data)
            return note
    return None


def delete_note(user_id, chat_id, note_id):
    """Delete a note. Returns True if deleted, False if not found."""
    data = _load(user_id)
    key = str(chat_id)
    notes = data.get(key, [])
    new_notes = [n for n in notes if n["id"] != note_id]
    if len(new_notes) == len(notes):
        return False
    data[key] = new_notes
    _save(user_id, data)
    return True


def get_note(user_id, chat_id, note_id):
    """Fetch a single note by id. Returns note dict or None."""
    for note in list_notes(user_id, chat_id):
        if note["id"] == note_id:
            return note
    return None
