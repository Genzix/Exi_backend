import json
import os
from datetime import datetime, timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

PINNED_MESSAGES_DIR = os.path.join(settings.BASE_DIR, "data", "pinned_messages")
os.makedirs(PINNED_MESSAGES_DIR, exist_ok=True)


def _cache_key(chat_id):
    return f"pinned_msgs:{chat_id}"


def _file_path(chat_id):
    return os.path.join(PINNED_MESSAGES_DIR, f"{chat_id}.json")


def _is_expired(record, now):
    exp = record.get("expires_at")
    if not exp:
        return False
    try:
        dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt)
        return dt <= now
    except Exception:
        return False


def get_pinned_records(chat_id):
    cid = str(chat_id)
    now = timezone.now()
    records = cache.get(_cache_key(cid))
    if records is None:
        fpath = _file_path(cid)
        if os.path.exists(fpath):
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    records = json.load(f)
            except Exception:
                records = []
        else:
            records = []

    active = [r for r in (records or []) if isinstance(r, dict) and not _is_expired(r, now)]
    if len(active) != len(records or []):
        _save_pinned_records(cid, active)
    else:
        cache.set(_cache_key(cid), active, timeout=3600)
    return active


def _save_pinned_records(chat_id, records):
    cid = str(chat_id)
    cache.set(_cache_key(cid), records, timeout=3600)
    fpath = _file_path(cid)
    tmp_path = f"{fpath}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(records, f, indent=2)
    os.replace(tmp_path, fpath)


def pin_message(chat_id, message_id, user_id, duration_hours=None):
    records = get_pinned_records(chat_id)
    mid = str(message_id)
    records = [r for r in records if r.get("message_id") != mid]

    now = timezone.now()
    expires_at = None
    if duration_hours is not None:
        try:
            hrs = float(duration_hours)
            if hrs > 0:
                expires_at = (now + timedelta(hours=hrs)).isoformat()
        except (TypeError, ValueError):
            pass

    entry = {
        "message_id": mid,
        "pinned_by": user_id,
        "pinned_at": now.isoformat(),
        "expires_at": expires_at,
    }
    records.insert(0, entry)
    _save_pinned_records(chat_id, records)
    return entry, records


def unpin_message(chat_id, message_id):
    records = get_pinned_records(chat_id)
    mid = str(message_id)
    updated = [r for r in records if r.get("message_id") != mid]
    if len(updated) != len(records):
        _save_pinned_records(chat_id, updated)
    return updated


def is_message_pinned(chat_id, message_id):
    mid = str(message_id)
    return any(r.get("message_id") == mid for r in get_pinned_records(chat_id))
