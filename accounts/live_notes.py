import json
import logging
import os
import time
from datetime import datetime, timedelta
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

# Directory for storing live notes persistently across restarts
LIVE_NOTES_DIR = os.path.join(settings.BASE_DIR, "data", "live_notes")
os.makedirs(LIVE_NOTES_DIR, exist_ok=True)

LIVE_NOTE_PRESETS = [
    {
        "id": "movie",
        "text": "In a movie",
        "emoji": "🍿",
        "category": "entertainment",
        "description": "Watching a movie in theater or home",
    },
    {
        "id": "busy",
        "text": "Busy",
        "emoji": "⛔",
        "category": "status",
        "description": "Busy right now, will reply later",
    },
    {
        "id": "working",
        "text": "At work",
        "emoji": "💼",
        "category": "work",
        "description": "Focused on work tasks",
    },
    {
        "id": "gaming",
        "text": "Gaming",
        "emoji": "🎮",
        "category": "entertainment",
        "description": "Playing video games",
    },
    {
        "id": "studying",
        "text": "Studying",
        "emoji": "📚",
        "category": "education",
        "description": "Reading or preparing for exams",
    },
    {
        "id": "sleeping",
        "text": "Sleeping",
        "emoji": "😴",
        "category": "status",
        "description": "Resting, do not disturb",
    },
    {
        "id": "gym",
        "text": "Working out",
        "emoji": "🏋️",
        "category": "fitness",
        "description": "At the gym or exercising",
    },
    {
        "id": "traveling",
        "text": "Traveling",
        "emoji": "✈️",
        "category": "travel",
        "description": "On a flight or on the road",
    },
    {
        "id": "music",
        "text": "Listening to music",
        "emoji": "🎧",
        "category": "entertainment",
        "description": "Vibing to tunes",
    },
    {
        "id": "eating",
        "text": "Eating",
        "emoji": "🍽️",
        "category": "food",
        "description": "Having a meal",
    },
    {
        "id": "coffee",
        "text": "Coffee break",
        "emoji": "☕",
        "category": "food",
        "description": "Grabbing a cup of coffee",
    },
    {
        "id": "driving",
        "text": "Driving",
        "emoji": "🚗",
        "category": "travel",
        "description": "On the move, hands-free only",
    },
    {
        "id": "vacation",
        "text": "On vacation",
        "emoji": "🏖️",
        "category": "travel",
        "description": "Relaxing on holiday",
    },
    {
        "id": "available",
        "text": "Available to chat",
        "emoji": "💬",
        "category": "status",
        "description": "Free and ready to talk",
    },
]

PRESET_MAP = {p["id"]: p for p in LIVE_NOTE_PRESETS}


def _cache_key(user_id):
    return f"live_note:{user_id}"


def _file_path(user_id):
    return os.path.join(LIVE_NOTES_DIR, f"{user_id}.json")


def _version_key(user_id):
    return f"live_note_ver:{user_id}"


def _next_version(user_id):
    """A number that only grows for this user's note: set, edit and clear
    each take the next one. Clients keep the highest they have seen per
    person and drop any event below it, so a push that arrives late (two
    quick edits, a reconnect replaying the feed) can never undo a newer one.

    Wall-clock milliseconds, bumped past the last one handed out so two
    changes in the same millisecond still order.
    """
    key = _version_key(user_id)
    now_ms = int(time.time() * 1000)
    try:
        last = int(cache.get(key) or 0)
    except (TypeError, ValueError):
        last = 0
    version = max(now_ms, last + 1)
    cache.set(key, version, timeout=None)
    return version


def user_summary(u):
    """The person a note belongs to, as the feed and socket pushes show them."""
    photo = None
    try:
        photo = u.profile_photo.url if u.profile_photo else None
    except Exception:
        photo = None
    return {
        "id": u.id,
        "username": u.username,
        "display_name": u.display_name or u.username,
        "full_name": u.full_name or "",
        "profile_photo": photo,
        "exi_id": u.exi_id,
        "is_online": u.is_online,
    }


def get_live_note(user_id):
    """
    Returns the user's active live note dictionary, or None if expired or unset.
    """
    uid = str(user_id)
    cached = cache.get(_cache_key(uid))
    if cached is not None:
        if cached == "":
            return None
        # Check expiration
        expires_at = cached.get("expires_at")
        if expires_at:
            try:
                exp_dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                if timezone.is_naive(exp_dt):
                    exp_dt = timezone.make_aware(exp_dt)
                if timezone.now() > exp_dt:
                    clear_live_note_by_id(uid)
                    return None
            except Exception:
                pass
        return cached

    fpath = _file_path(uid)
    if os.path.exists(fpath):
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)

            expires_at = data.get("expires_at")
            if expires_at:
                exp_dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                if timezone.is_naive(exp_dt):
                    exp_dt = timezone.make_aware(exp_dt)
                if timezone.now() > exp_dt:
                    clear_live_note_by_id(uid)
                    return None

            cache.set(_cache_key(uid), data, timeout=3600)
            return data
        except Exception as e:
            logger.warning("Error reading live note for user %s: %s", uid, e)

    cache.set(_cache_key(uid), "", timeout=3600)
    return None


def clear_live_note_by_id(user_id):
    """Clears live note from cache and storage by user_id."""
    uid = str(user_id)
    cache.set(_cache_key(uid), "", timeout=3600)
    fpath = _file_path(uid)
    if os.path.exists(fpath):
        try:
            os.remove(fpath)
        except Exception:
            pass


def clear_live_note(user):
    """Clears live note for a user instance and updates status_message."""
    clear_live_note_by_id(user.id)
    try:
        user.status_message = ""
        user.save(update_fields=["status_message"])
    except Exception:
        pass
    version = _next_version(user.id)
    broadcast_live_note_update(user, None, action="cleared", version=version)
    return {"detail": "Live note cleared successfully.", "version": version}


def broadcast_live_note_update(user, note_record, action="set", version=None):
    """Push a change to [user]'s note, as it happens, to every open app that
    shows it: their contacts and direct-chat partners, and [user]'s own other
    devices.

    Each recipient gets it twice over: on `ws/calls/` (the user socket every
    signed-in app already keeps open, as `live_note_event`) and on
    `ws/notes/` (the dedicated notes socket, as `live_note_updated`). The
    frame carries the person and a [version], so a client can upsert a
    contact it had never seen and ignore anything older than it holds.

    Best effort: a push that fails is logged, never raised, so it can't turn
    a saved note into an error for the person who set it. Anyone missed
    catches up on their next feed fetch (reconnect, resume, launch).
    """
    try:
        import asyncio

        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer is None:
            return

        if version is None:
            version = (note_record or {}).get("version") or _next_version(user.id)
        recipient_ids = set(_get_live_note_audience_user_ids(user))
        recipient_ids.add(user.id)

        body = {
            "user_id": user.id,
            "user": user_summary(user),
            "action": action,
            "live_note": note_record,
            "version": version,
            "sent_at": timezone.now().isoformat(),
        }
        notes_payload = {"type": "live_note_updated", **body}
        user_payload = {"type": "live_note_event", **body}

        async def _fan_out():
            sends = []
            for uid in recipient_ids:
                sends.append(channel_layer.group_send(f"user_notes_{uid}", notes_payload))
                sends.append(channel_layer.group_send(f"user_calls_{uid}", user_payload))
            results = await asyncio.gather(*sends, return_exceptions=True)
            for r in results:
                if isinstance(r, Exception):
                    logger.warning("live note push for user %s failed: %s", user.id, r)

        # One trip into the event loop for the whole audience, not one each.
        async_to_sync(_fan_out)()
    except Exception:
        logger.exception("live note %s push failed for user %s", action, getattr(user, "id", None))


def set_live_note(user, data):
    """
    Creates or updates a user's live note.
    Accepts:
      - preset: "movie", "busy", "working", etc.
      - text: custom note text (or override preset text)
      - emoji: optional emoji (defaults to preset's emoji or empty string)
      - duration_hours: hours until note expires (default 24; 0 or None for never)
    """
    preset_id = (data.get("preset") or data.get("preset_id") or "").strip().lower()
    preset = PRESET_MAP.get(preset_id)

    custom_text = (data.get("text") or data.get("note") or data.get("content") or "").strip()
    custom_emoji = (data.get("emoji") or "").strip()

    if not preset and not custom_text:
        return None, "Either a valid preset or custom text is required."

    if preset and not custom_text:
        text = preset["text"]
        emoji = custom_emoji or preset["emoji"]
        is_custom = False
    elif preset and custom_text:
        text = custom_text
        emoji = custom_emoji or preset["emoji"]
        is_custom = True
    else:
        text = custom_text
        emoji = custom_emoji
        is_custom = True

    text = text[:100]
    emoji = emoji[:10]

    # Handle duration / expiration (default 24h)
    duration_hours = data.get("duration_hours")
    if duration_hours is None and "duration_minutes" in data:
        try:
            mins = int(data["duration_minutes"])
            duration_hours = round(mins / 60, 2)
        except Exception:
            duration_hours = 24
    elif duration_hours is None:
        duration_hours = 24

    expires_at = None
    try:
        hrs = float(duration_hours)
        if hrs > 0:
            expires_at = timezone.now() + timedelta(hours=hrs)
        else:
            expires_at = None
    except Exception:
        expires_at = timezone.now() + timedelta(hours=24)

    now_iso = timezone.now().isoformat()
    note_record = {
        "user_id": user.id,
        "text": text,
        "emoji": emoji,
        "preset": preset_id if preset else None,
        "is_custom": is_custom,
        "created_at": now_iso,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "duration_hours": duration_hours,
        "is_active": True,
        "updated_at": now_iso,
        "version": _next_version(user.id),
    }

    # Save to disk and cache
    uid = str(user.id)
    cache.set(_cache_key(uid), note_record, timeout=3600)
    fpath = _file_path(uid)
    try:
        tmp_path = f"{fpath}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(note_record, f, indent=2)
        os.replace(tmp_path, fpath)
    except Exception as e:
        logger.error("Failed to save live note for user %s: %s", uid, e)

    # Sync to user status_message for convenience
    try:
        full_status = f"{emoji} {text}".strip()[:100]
        user.status_message = full_status
        user.save(update_fields=["status_message"])
    except Exception:
        pass

    broadcast_live_note_update(user, note_record, action="set")
    return note_record, None


def _get_live_note_audience_user_ids(user):
    """Return user IDs of contacts and recent direct chat partners for `user`."""
    from accounts.user_preferences import get_section_preferences
    from chats.models import ConversationParticipant
    User = get_user_model()

    from django.db.models import Q
    from accounts.models import BlockedUser, normalize_phone

    contact_user_ids = set()

    # 1. Address book contacts (by user_id, exi_id, or phone). Matched in
    #    two batched queries rather than one or two per contact.
    contacts_pref = get_section_preferences(user.id, "contacts") or {}
    contact_list = contacts_pref.get("contact_list", []) or []
    exi_ids, phones = set(), set()
    for c in contact_list:
        if not isinstance(c, dict):
            continue
        uid = c.get("matched_user_id")
        if uid:
            try:
                contact_user_ids.add(int(uid))
            except (TypeError, ValueError):
                pass
            continue
        exi_val = (c.get("exi_id") or "").strip()
        if exi_val:
            exi_ids.add(exi_val.lower())
            continue
        p = (c.get("phone_number") or "").strip()
        if p:
            try:
                normalized = normalize_phone(p)
            except Exception:
                normalized = None
            if normalized:
                phones.add(normalized)

    if exi_ids:
        exi_q = Q()
        for e in exi_ids:
            exi_q |= Q(exi_id__iexact=e)
        contact_user_ids.update(
            User.objects.filter(exi_q, is_active=True).values_list("id", flat=True)
        )
    if phones:
        contact_user_ids.update(
            User.objects.filter(phone__in=phones, is_active=True).values_list("id", flat=True)
        )

    # 2. Recent direct chat partners
    conv_partner_ids = list(
        ConversationParticipant.objects.filter(
            conversation__type="direct",
            conversation__participants=user,
            deleted_at__isnull=True,
        )
        .exclude(user=user)
        .values_list("user_id", flat=True)
    )
    for uid in conv_partner_ids:
        contact_user_ids.add(uid)

    contact_user_ids.discard(user.id)
    contact_user_ids.discard(None)
    if not contact_user_ids:
        return contact_user_ids

    # 3. Never across a block, in either direction.
    blocked = set()
    for a, b in BlockedUser.objects.filter(
        Q(blocker=user, blocked_id__in=contact_user_ids)
        | Q(blocked=user, blocker_id__in=contact_user_ids)
    ).values_list("blocker_id", "blocked_id"):
        blocked.add(b if a == user.id else a)
    return contact_user_ids - blocked


def get_contacts_live_notes_feed(user):
    """
    Collects active live notes from user's contacts and recent direct chat partners.
    """
    User = get_user_model()
    contact_user_ids = _get_live_note_audience_user_ids(user)

    feed = []
    if contact_user_ids:
        users = User.objects.filter(id__in=contact_user_ids)
        for u in users:
            note = get_live_note(u.id)
            if note:
                feed.append({"user": user_summary(u), "note": note})

    # Sort newest notes first
    feed.sort(key=lambda item: item["note"].get("created_at", ""), reverse=True)
    return feed
