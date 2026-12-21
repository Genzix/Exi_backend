import json
import logging
import os
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

# Directory for persisting chat permissions across server restarts without DB migrations
CHAT_PERMS_DIR = os.path.join(settings.BASE_DIR, "data", "chat_permissions")
os.makedirs(CHAT_PERMS_DIR, exist_ok=True)

DEFAULT_PERMISSIONS = {
    "messages_enabled": True,
    "calls_enabled": True,
    "video_calls_enabled": True,
    "media_enabled": True,
}

EXI_ID_DEFAULT_PERMISSIONS = {
    "messages_enabled": True,
    "calls_enabled": False,
    "video_calls_enabled": False,
    "media_enabled": False,
}


def _cache_key(conversation_id):
    return f"chat_perms:{conversation_id}"


def _file_path(conversation_id):
    return os.path.join(CHAT_PERMS_DIR, f"{conversation_id}.json")


def _to_bool(val, default=True):
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        v = val.strip().lower()
        if v in ("true", "1", "yes", "on", "t"):
            return True
        if v in ("false", "0", "no", "off", "f"):
            return False
    return bool(val)


def normalize_permissions(raw_data):
    """
    Normalizes various key names and casings for chat permissions:
    - messages_enabled / enable_messages / "Messages Enabled"
    - calls_enabled / enable_calls / "Enable Calls" / allow_calls / let_call_you
    - media_enabled / enable_media / "Enable Media" / allow_media
    """
    if not isinstance(raw_data, dict):
        return {}

    # If nested under 'permissions', unwrap it
    if "permissions" in raw_data and isinstance(raw_data["permissions"], dict):
        raw_data = {**raw_data, **raw_data["permissions"]}

    normalized = {}

    # Messages / Chat
    for key in (
        "messages_enabled",
        "enable_messages",
        "Messages Enabled",
        "messages",
        "allow_messages",
        "can_message",
        "chat_enabled",
        "chat",
    ):
        if key in raw_data:
            normalized["messages_enabled"] = _to_bool(raw_data[key], True)
            break

    # Voice Calls
    for key in (
        "calls_enabled",
        "enable_calls",
        "Enable Calls",
        "calls",
        "allow_calls",
        "let_call_you",
        "voice_calls_enabled",
        "enable_voice_calls",
        "allow_voice_calls",
        "voice_calls",
        "can_call",
    ):
        if key in raw_data:
            normalized["calls_enabled"] = _to_bool(raw_data[key], True)
            break

    # Video Calls
    for key in (
        "video_calls_enabled",
        "enable_video_calls",
        "Enable Video Calls",
        "video_calls",
        "allow_video_calls",
        "can_video_call",
    ):
        if key in raw_data:
            normalized["video_calls_enabled"] = _to_bool(raw_data[key], True)
            break

    # The app has a single "Calls" switch and sends only `calls_enabled`.
    # Without this, a first-contact chat (which starts with video calls
    # explicitly off) kept video calls refused after Calls was allowed.
    # A client that sends video separately still decides it on its own.
    if "calls_enabled" in normalized and "video_calls_enabled" not in normalized:
        normalized["video_calls_enabled"] = normalized["calls_enabled"]

    # Media
    for key in ("media_enabled", "enable_media", "Enable Media", "media", "allow_media", "can_media"):
        if key in raw_data:
            normalized["media_enabled"] = _to_bool(raw_data[key], True)
            break

    if "calls_requested" in raw_data:
        normalized["calls_requested"] = _to_bool(raw_data["calls_requested"], False)

    if "media_requested" in raw_data:
        normalized["media_requested"] = _to_bool(raw_data["media_requested"], False)

    if "setup_completed" in raw_data:
        normalized["setup_completed"] = _to_bool(raw_data["setup_completed"], True)

    return normalized


def get_chat_permissions_record(conversation_id):
    """
    Loads full permissions record for a conversation from cache or disk.
    Structure:
    {
        "conversation_id": "<uuid>",
        "default": {"messages_enabled": true, "calls_enabled": true, "media_enabled": true},
        "participants": {
            "<user_id>": {"messages_enabled": true, "calls_enabled": true, "media_enabled": true}
        }
    }
    """
    cid = str(conversation_id)
    cached = cache.get(_cache_key(cid))
    if cached is not None:
        return cached

    fpath = _file_path(cid)
    if os.path.exists(fpath):
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            cache.set(_cache_key(cid), data, timeout=3600)
            return data
        except Exception as e:
            logger.warning("Error reading chat permissions for %s: %s", cid, e)

    record = {
        "conversation_id": cid,
        "default": dict(DEFAULT_PERMISSIONS),
        "participants": {},
    }
    return record


def save_chat_permissions_record(conversation_id, record):
    """Saves full permissions record to disk and cache."""
    cid = str(conversation_id)
    cache.set(_cache_key(cid), record, timeout=3600)
    fpath = _file_path(cid)
    try:
        tmp_path = f"{fpath}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2)
        os.replace(tmp_path, fpath)
    except Exception as e:
        logger.error("Failed to save chat permissions for %s: %s", cid, e)


def _record_base_defaults(record):
    base = dict(record.get("default", DEFAULT_PERMISSIONS))
    if "video_calls_enabled" not in base:
        base["video_calls_enabled"] = base.get("calls_enabled", True)
    return base


def get_chat_permissions(conversation_id, user_id=None):
    """
    Returns effective permissions dictionary for a user in a conversation:
    {'messages_enabled': bool, 'calls_enabled': bool, 'video_calls_enabled': bool, 'media_enabled': bool}
    """
    record = get_chat_permissions_record(conversation_id)
    base = _record_base_defaults(record)

    if user_id is not None:
        uid = str(user_id)
        part_perms = record.get("participants", {}).get(uid)
        if part_perms and isinstance(part_perms, dict):
            base.update(part_perms)
            if "video_calls_enabled" not in part_perms and "calls_enabled" in part_perms:
                base["video_calls_enabled"] = part_perms["calls_enabled"]

    return {
        "messages_enabled": base.get("messages_enabled", True),
        "calls_enabled": base.get("calls_enabled", True),
        "video_calls_enabled": base.get("video_calls_enabled", base.get("calls_enabled", True)),
        "media_enabled": base.get("media_enabled", True),
    }


def get_chat_permissions_display(conversation_id, user_id=None):
    """
    Returns snake_case, enable_*, and can_* capability flags for frontends.
    """
    perms = get_chat_permissions(conversation_id, user_id)
    record = get_chat_permissions_record(conversation_id)
    return {
        "messages_enabled": perms["messages_enabled"],
        "calls_enabled": perms["calls_enabled"],
        "video_calls_enabled": perms["video_calls_enabled"],
        "media_enabled": perms["media_enabled"],
        "enable_messages": perms["messages_enabled"],
        "enable_calls": perms["calls_enabled"],
        "enable_video_calls": perms["video_calls_enabled"],
        "enable_media": perms["media_enabled"],
        "can_message": perms["messages_enabled"],
        "can_call": perms["calls_enabled"],
        "can_video_call": perms["video_calls_enabled"],
        "can_media": perms["media_enabled"],
        "connection_source": record.get("connection_source"),
        "is_exi_id_only": record.get("connection_source") == "exi_id",
        "show_exi_restrictions": record.get("connection_source") == "exi_id",
    }


def broadcast_chat_permissions_update(conversation_id, user_id):
    """Broadcast updated chat permissions to live WebSocket participants."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer is None:
            return
        async_to_sync(channel_layer.group_send)(
            f"chat_{conversation_id}",
            {
                "type": "chat_permissions_broadcast",
                "user_id": user_id,
                "permissions": get_chat_permissions_display(conversation_id, user_id),
            },
        )
    except Exception:
        pass
    _notify_participants_permissions_changed(conversation_id, user_id)


def _notify_participants_permissions_changed(conversation_id, user_id):
    """`chat_permissions_updated` on every participant's own `ws/calls/`
    socket, so an app that isn't showing this chat still learns that it
    may now call (or no longer may) without reopening it."""
    try:
        from chats.models import Conversation
        from chats.utils import broadcast_inbox_event

        conv = Conversation.objects.prefetch_related("participants").get(id=conversation_id)
        for participant in conv.participants.all():
            broadcast_inbox_event(
                participant.id, "chat_permissions_updated", conversation_id, user_id
            )
    except Exception:
        logger.debug("permission inbox broadcast failed for %s", conversation_id, exc_info=True)


def update_chat_permissions(conversation_id, user_id, raw_perms, set_as_default=False):
    """
    Updates permissions for a specific participant (and optionally conversation default).
    Returns the display format of updated permissions.
    """
    norm = normalize_permissions(raw_perms)
    if not norm:
        return get_chat_permissions_display(conversation_id, user_id)

    record = get_chat_permissions_record(conversation_id)
    if "participants" not in record:
        record["participants"] = {}

    uid = str(user_id) if user_id is not None else None
    if uid:
        current = record["participants"].get(uid, _get_initial_participant_permissions(conversation_id))
        current.update(norm)
        record["participants"][uid] = current
        # Turning something on answers the other person's request for it.
        _answer_requests(record, uid, _enabled_kinds(current))

    if set_as_default or uid is None:
        if "default" not in record:
            record["default"] = dict(DEFAULT_PERMISSIONS)
        record["default"].update(norm)

    save_chat_permissions_record(conversation_id, record)
    return get_chat_permissions_display(conversation_id, user_id)


def _get_initial_participant_permissions(conversation_id):
    """
    In direct conversations started via EXI ID, messages start enabled while voice calls,
    video calls, and media start disabled unless explicitly allowed.
    """
    from chats.models import Conversation
    try:
        conv = Conversation.objects.get(id=conversation_id)
        if conv.type == "direct":
            return {
                "messages_enabled": True,
                "calls_enabled": False,
                "video_calls_enabled": False,
                "media_enabled": False,
                "calls_requested": False,
                "video_calls_requested": False,
                "media_requested": False,
                "setup_completed": False,
            }
    except Exception:
        pass
    return {
        "messages_enabled": True,
        "calls_enabled": True,
        "video_calls_enabled": True,
        "media_enabled": True,
        "calls_requested": False,
        "video_calls_requested": False,
        "media_requested": False,
        "setup_completed": False,
    }


def apply_contact_connection_permissions(
    conversation_id,
    user_id,
    other_user_id=None,
    *,
    source="exi_id",
    user_permissions=None,
    other_permissions=None,
):
    """
    Initialize or sync direct-chat permissions from a contact-addition method:
    - source='phone': full access by default (Chat, Voice Calls, Video Calls, Media enabled)
    - source='exi_id': custom permissions per capability (defaults to Chat=True, Voice=False, Video=False, Media=False)
    """
    record = get_chat_permissions_record(conversation_id)
    record.setdefault("participants", {})
    record["connection_source"] = source

    base_default = dict(DEFAULT_PERMISSIONS if source == "phone" else EXI_ID_DEFAULT_PERMISSIONS)
    record["default"] = base_default

    def _entry_for(raw_override):
        merged = dict(base_default)
        norm = normalize_permissions(raw_override or {})
        for key in ("messages_enabled", "calls_enabled", "video_calls_enabled", "media_enabled"):
            if key in norm:
                merged[key] = norm[key]
        merged.setdefault("calls_requested", False)
        merged.setdefault("video_calls_requested", False)
        merged.setdefault("media_requested", False)
        merged["setup_completed"] = bool(raw_override) or (source == "phone")
        return merged

    if user_id is not None:
        uid = str(user_id)
        existing = record["participants"].get(uid, {})
        updated = _entry_for(user_permissions)
        if existing and not user_permissions:
            updated = {**updated, **existing}
        elif existing:
            updated = {**existing, **updated}
        record["participants"][uid] = updated

    if other_user_id is not None:
        oid = str(other_user_id)
        existing_other = record["participants"].get(oid, {})
        updated_other = _entry_for(other_permissions)
        if existing_other and not other_permissions:
            updated_other = {**updated_other, **existing_other}
        elif existing_other:
            updated_other = {**existing_other, **updated_other}
        record["participants"][oid] = updated_other

    save_chat_permissions_record(conversation_id, record)
    broadcast_chat_permissions_update(conversation_id, user_id)
    return record


# The request flag on a participant ("<kind>_requested") is that person
# asking the *other* side. It stays true only while the request is open:
# allowing the kind or declining it clears it, so a request is shown once
# and answered once instead of coming back on every refresh.
REQUEST_COOLDOWN_SECONDS = 24 * 60 * 60

_REQUEST_FLAGS = {
    "calls": ("calls_requested", "video_calls_requested"),
    "video_calls": ("video_calls_requested",),
    "media": ("media_requested",),
}

_ENABLED_KEY = {
    "calls": "calls_enabled",
    "video_calls": "video_calls_enabled",
    "media": "media_enabled",
}


def _permission_kind(permission_type):
    """'calls' / 'video_calls' / 'media' for any accepted spelling, else None."""
    perm = str(permission_type or "").lower().strip()
    if perm in ("video", "video_call", "video_calls"):
        return "video_calls"
    if perm in ("calls", "call", "voice", "voice_call", "voice_calls"):
        return "calls"
    if perm in ("media", "photos", "files", "photo"):
        return "media"
    return None


def _enabled_kinds(part):
    return [kind for kind, key in _ENABLED_KEY.items() if part.get(key)]


def _answer_requests(record, answering_uid, kinds):
    """Closes every other participant's open request for ``kinds``: the
    person who answers (allows or declines) is ``answering_uid``. Returns
    True when a flag changed. The caller saves ``record``."""
    changed = False
    for other_uid, part in record.get("participants", {}).items():
        if other_uid == str(answering_uid):
            continue
        for kind in kinds:
            for flag in _REQUEST_FLAGS.get(kind, ()):
                if part.get(flag):
                    part[flag] = False
                    changed = True
    return changed


def _other_participant_part(record, conversation_id, requester_id):
    """The other participant's stored entry in a direct chat ({} if none)."""
    from chats.models import Conversation

    try:
        conv = Conversation.objects.prefetch_related("participants").get(id=conversation_id)
    except Exception:
        return {}
    other = conv.participants.exclude(id=requester_id).first()
    if other is None:
        return {}
    return record.get("participants", {}).get(str(other.id), {})


def record_permission_request(conversation_id, requester_id, permission_type):
    """
    Records that requester_id asks the other party for calls, video_calls or
    media. Returns ``(status, retry_after_seconds)``:

    - ``"requested"``: a new request; the caller announces it.
    - ``"already_requested"``: one is still open — nothing new to announce.
    - ``"already_allowed"``: the other side already allows it.
    - ``"too_soon"``: asked within the cooldown (after it was declined).
    - ``"invalid"``: unknown permission type.
    """
    import time

    kind = _permission_kind(permission_type)
    if kind is None:
        return "invalid", None

    record = get_chat_permissions_record(conversation_id)
    record.setdefault("participants", {})
    uid = str(requester_id)
    current = record["participants"].get(uid, _get_initial_participant_permissions(conversation_id))

    connection_source = record.get("connection_source") or "exi_id"
    defaults = record.get(
        "default", EXI_ID_DEFAULT_PERMISSIONS if connection_source == "exi_id" else DEFAULT_PERMISSIONS
    )
    other_part = _other_participant_part(record, conversation_id, requester_id)
    enabled_key = _ENABLED_KEY[kind]
    if bool(other_part.get(enabled_key, defaults.get(enabled_key, False))):
        return "already_allowed", None

    flag = f"{kind}_requested"
    if current.get(flag):
        return "already_requested", None

    asked_at = current.get(f"{kind}_requested_at")
    now = time.time()
    if isinstance(asked_at, (int, float)) and now - asked_at < REQUEST_COOLDOWN_SECONDS:
        return "too_soon", int(REQUEST_COOLDOWN_SECONDS - (now - asked_at))

    current[flag] = True
    current[f"{kind}_requested_at"] = now
    record["participants"][uid] = current
    save_chat_permissions_record(conversation_id, record)
    broadcast_chat_permissions_update(conversation_id, requester_id)
    return "requested", None


def decline_permission_request(conversation_id, user_id, permission_type):
    """
    "Not now" on the other person's request: closes it without changing
    any switch. They aren't told, and can ask again after the cooldown
    (counted from when they asked). Returns False for an unknown type.
    """
    kind = _permission_kind(permission_type)
    if kind is None:
        return False
    record = get_chat_permissions_record(conversation_id)
    if _answer_requests(record, user_id, [kind]):
        save_chat_permissions_record(conversation_id, record)
        broadcast_chat_permissions_update(conversation_id, user_id)
    return True


def complete_chat_permission_setup(
    conversation_id,
    user_id,
    action=None,
    calls_enabled=None,
    video_calls_enabled=None,
    media_enabled=None,
):
    """
    Handles the 'New chat with <Name>' choices:
    - 'keep_messages_only': voice calls=False, video calls=False, media=False
    - 'allow_selected': voice calls, video calls, and media set to passed booleans
    - 'decide_later': leaves settings untouched, marks setup_completed=True
    """
    record = get_chat_permissions_record(conversation_id)
    if "participants" not in record:
        record["participants"] = {}
    uid = str(user_id)
    current = record["participants"].get(uid, _get_initial_participant_permissions(conversation_id))

    if action == "keep_messages_only":
        current["calls_enabled"] = False
        current["video_calls_enabled"] = False
        current["media_enabled"] = False
    else:
        if calls_enabled is not None:
            current["calls_enabled"] = _to_bool(calls_enabled, False)
        if video_calls_enabled is not None:
            current["video_calls_enabled"] = _to_bool(video_calls_enabled, False)
        elif calls_enabled is not None:
            # One "Calls" choice covers video too (see normalize_permissions).
            current["video_calls_enabled"] = current["calls_enabled"]
        if media_enabled is not None:
            current["media_enabled"] = _to_bool(media_enabled, False)

    current["setup_completed"] = True
    record["participants"][uid] = current
    _answer_requests(record, uid, _enabled_kinds(current))
    save_chat_permissions_record(conversation_id, record)
    broadcast_chat_permissions_update(conversation_id, user_id)
    return current


def get_chat_connection_flow_data(conversation_id, request_user, request=None):
    """
    Constructs the bilateral permission state and the two bottom sheets:
    1. 'New chat with <Name>' sheet (Image 1)
    2. 'Calls & media' sheet (Image 2)
    Along with header status bar chips: 'Kabir can: [Message] [Call] [Media] (i)'
    """
    from chats.models import Conversation

    record = get_chat_permissions_record(conversation_id)
    cid = str(conversation_id)
    uid = str(request_user.id)

    try:
        conv = Conversation.objects.prefetch_related("participants").get(id=conversation_id)
    except Exception:
        conv = None

    other = None
    if conv and conv.type == "direct":
        other = conv.participants.exclude(id=request_user.id).first()

    first_name = (getattr(other, "first_name", "") or "").strip() if other else ""
    display_name = getattr(other, "display_name", "") or getattr(other, "full_name", "") or (other.username if other else "User")
    name = first_name or display_name or "Member"
    username = other.username if other else ""
    handle = f"@{username}" if username else "@user"
    avatar_initial = (name[0] if name else "K").upper()

    photo_url = None
    if other and getattr(other, "profile_photo", None):
        try:
            photo_url = request.build_absolute_uri(other.profile_photo.url) if request else other.profile_photo.url
        except Exception:
            pass

    # Participant states
    part_records = record.get("participants", {})
    my_part = part_records.get(uid, {})
    other_uid = str(other.id) if other else None
    other_part = part_records.get(other_uid, {}) if other_uid else {}

    connection_source = record.get("connection_source") or "exi_id"
    default_perms = record.get("default", EXI_ID_DEFAULT_PERMISSIONS if connection_source == "exi_id" else DEFAULT_PERMISSIONS)
    default_msg = bool(default_perms.get("messages_enabled", True))
    default_call = bool(default_perms.get("calls_enabled", connection_source == "phone"))
    default_video = bool(default_perms.get("video_calls_enabled", default_call))
    default_media = bool(default_perms.get("media_enabled", connection_source == "phone"))

    user_allows_calls = bool(my_part.get("calls_enabled", default_call))
    user_allows_video_calls = bool(my_part.get("video_calls_enabled", my_part.get("calls_enabled", default_video)))
    user_allows_media = bool(my_part.get("media_enabled", default_media))
    messages_enabled = bool(my_part.get("messages_enabled", default_msg))

    other_allows_calls = bool(other_part.get("calls_enabled", default_call))
    other_allows_video_calls = bool(other_part.get("video_calls_enabled", other_part.get("calls_enabled", default_video)))
    other_allows_media = bool(other_part.get("media_enabled", default_media))

    # A request for something already allowed is answered, whatever an
    # older record still says.
    other_asked_calls = bool(other_part.get("calls_requested", False)) and not user_allows_calls
    other_asked_video_calls = (
        bool(other_part.get("video_calls_requested", False)) and not user_allows_video_calls
    )
    other_asked_media = bool(other_part.get("media_requested", False)) and not user_allows_media

    user_asked_calls = bool(my_part.get("calls_requested", False)) and not other_allows_calls
    user_asked_video_calls = (
        bool(my_part.get("video_calls_requested", False)) and not other_allows_video_calls
    )
    user_asked_media = bool(my_part.get("media_requested", False)) and not other_allows_media

    setup_completed = my_part.get("setup_completed", connection_source == "phone")

    # Compute Voice & Video Calls Status Badges
    if user_allows_calls and other_allows_calls:
        call_badge = "• Enabled"
        call_status = "enabled"
    elif user_allows_calls and not other_allows_calls:
        call_badge = "• Incoming only"
        call_status = "incoming_only"
    elif not user_allows_calls and other_allows_calls:
        call_badge = "• Outgoing only"
        call_status = "outgoing_only"
    else:
        call_badge = "• Off"
        call_status = "off"

    if user_allows_video_calls and other_allows_video_calls:
        video_call_badge = "• Enabled"
        video_call_status = "enabled"
    elif user_allows_video_calls and not other_allows_video_calls:
        video_call_badge = "• Incoming only"
        video_call_status = "incoming_only"
    elif not user_allows_video_calls and other_allows_video_calls:
        video_call_badge = "• Outgoing only"
        video_call_status = "outgoing_only"
    else:
        video_call_badge = "• Off"
        video_call_status = "off"

    # Compute Media Status Badge
    if user_allows_media and other_allows_media:
        media_badge = "• Enabled"
        media_status = "enabled"
    elif user_allows_media or other_allows_media:
        media_badge = "• Partial"
        media_status = "partial"
    else:
        media_badge = "• Off"
        media_status = "off"

    # Header chips (top bar)
    banner_text = f"{name} can"
    chips = [
        {
            "id": "message",
            "label": "Message",
            "enabled": messages_enabled,
            "status": "active" if messages_enabled else "off",
            "is_active": messages_enabled,
        },
        {
            "id": "call",
            "label": "Voice Call",
            "enabled": user_allows_calls,
            "status": "active" if user_allows_calls else "off",
            "is_active": user_allows_calls,
        },
        {
            "id": "video_call",
            "label": "Video Call",
            "enabled": user_allows_video_calls,
            "status": "active" if user_allows_video_calls else "off",
            "is_active": user_allows_video_calls,
        },
        {
            "id": "media",
            "label": "Media",
            "enabled": user_allows_media,
            "status": "active" if user_allows_media else "off",
            "is_active": user_allows_media,
        },
    ]

    # Sheet 1: "New chat with <Name>"
    new_chat_sheet = {
        "title": f"New chat with {name}",
        "subtitle": (
            f"Connected via phone number — Chat, Voice Calls, Video Calls, and Media are enabled."
            if connection_source == "phone"
            else f"You connected through an exi ID, so you can customize Chat, Voice Calls, Video Calls, and Media for {name}."
        ),
        "avatar_initial": avatar_initial,
        "avatar_photo": photo_url,
        "hand_wave": True,
        "setup_completed": setup_completed,
        "options": [
            {
                "id": "messages",
                "icon": "message",
                "title": "Chat / Messages",
                "subtitle": "Send and receive text messages",
                "badge": "Included" if messages_enabled else "Off",
                "enabled": messages_enabled,
                "disabled": False,
            },
            {
                "id": "calls",
                "icon": "phone",
                "title": "Voice Calls",
                "tag": f"{name} asked" if other_asked_calls else None,
                "has_asked": other_asked_calls,
                "subtitle": f"{name} can voice call you",
                "enabled": user_allows_calls,
            },
            {
                "id": "video_calls",
                "icon": "video",
                "title": "Video Calls",
                "tag": f"{name} asked" if other_asked_video_calls else None,
                "has_asked": other_asked_video_calls,
                "subtitle": f"{name} can video call you",
                "enabled": user_allows_video_calls,
            },
            {
                "id": "media",
                "icon": "image",
                "title": "Media",
                "tag": f"{name} asked" if other_asked_media else None,
                "has_asked": other_asked_media,
                "subtitle": "Photos, videos, files & voice notes",
                "enabled": user_allows_media,
            },
        ],
        "primary_action": {
            "label": "Allow selected" if (user_allows_calls or user_allows_video_calls or user_allows_media) else "Keep messages only",
            "action": "allow_selected" if (user_allows_calls or user_allows_video_calls or user_allows_media) else "keep_messages_only",
        },
        "secondary_action": {
            "label": "Decide later",
            "action": "decide_later",
        },
        "security_note": "Your phone number stays private. Change this any time.",
        "action_url": f"/api/chats/{cid}/permissions/setup/",
    }

    # Sheet 2: "Calls & media"
    calls_media_sheet = {
        "title": "Calls & media",
        "subtitle": f"You met {name} through an exi ID, so you choose what to allow.",
        "calls": {
            "title": "Voice Calls",
            "subtitle": "Audio calls",
            "badge": call_badge,
            "badge_status": call_status,
            "let_call_you": {
                "title": f"Let {name} voice call you",
                "subtitle": "Incoming voice calls ring through",
                "enabled": user_allows_calls,
                "action_url": f"/api/chats/{cid}/permissions/",
            },
            "other_call_status": {
                "title": f"{name} allows voice calls" if other_allows_calls else f"{name} hasn't allowed voice calls",
                "subtitle": f"You can voice call {name}" if other_allows_calls else "Ask — they decide",
                "status": "allowed" if other_allows_calls else ("requested" if user_asked_calls else "not_allowed"),
                "action_label": "Allowed" if other_allows_calls else ("Requested" if user_asked_calls else "Ask"),
                "can_ask": not other_allows_calls and not user_asked_calls,
                "ask_url": f"/api/chats/{cid}/permissions/ask/",
            },
        },
        "video_calls": {
            "title": "Video Calls",
            "subtitle": "Face-to-face video calls",
            "badge": video_call_badge,
            "badge_status": video_call_status,
            "let_video_call_you": {
                "title": f"Let {name} video call you",
                "subtitle": "Incoming video calls ring through",
                "enabled": user_allows_video_calls,
                "action_url": f"/api/chats/{cid}/permissions/",
            },
            "other_video_call_status": {
                "title": f"{name} allows video calls" if other_allows_video_calls else f"{name} hasn't allowed video calls",
                "subtitle": f"You can video call {name}" if other_allows_video_calls else "Ask — they decide",
                "status": "allowed" if other_allows_video_calls else ("requested" if user_asked_video_calls else "not_allowed"),
                "action_label": "Allowed" if other_allows_video_calls else ("Requested" if user_asked_video_calls else "Ask"),
                "can_ask": not other_allows_video_calls and not user_asked_video_calls,
                "ask_url": f"/api/chats/{cid}/permissions/ask/",
            },
        },
        "media": {
            "title": "Media",
            "subtitle": "Photos, videos, files & voice notes",
            "badge": media_badge,
            "badge_status": media_status,
            "allow_media": {
                "title": "Allow media in this chat",
                "subtitle": "Photos, videos, files & voice notes enabled" if user_allows_media else "Nothing is shared either way",
                "enabled": user_allows_media,
                "action_url": f"/api/chats/{cid}/permissions/",
            },
            "other_media_status": {
                "title": f"{name} allows media" if other_allows_media else f"{name} hasn't allowed media",
                "subtitle": f"Media is enabled by {name}" if other_allows_media else "Ask — they decide",
                "status": "allowed" if other_allows_media else ("requested" if user_asked_media else "not_allowed"),
                "action_label": "Allowed" if other_allows_media else ("Requested" if user_asked_media else "Ask"),
                "can_ask": not other_allows_media and not user_asked_media,
                "ask_url": f"/api/chats/{cid}/permissions/ask/",
            },
        },
        "security_note": "Your phone number stays private whatever you allow.",
    }

    # Profile Card info trigger
    info_button = {
        "id": "info",
        "icon": "info",
        "action_url": f"/api/chats/{cid}/profile-card/",
    }

    return {
        "chat_id": cid,
        "connection_source": connection_source,
        "is_exi_id_only": connection_source == "exi_id",
        "show_exi_restrictions": connection_source == "exi_id",
        "banner_text": banner_text,
        "chips": chips,
        "info_button": info_button,
        "other_user": {
            "id": other.id if other else None,
            "name": name,
            "first_name": first_name,
            "display_name": display_name,
            "username": username,
            "handle": handle,
            "exi_id": getattr(other, "exi_id", "") if other else "",
            "profile_photo": photo_url,
            "avatar_initial": avatar_initial,
            "banner_text": banner_text,
        } if other else None,
        "permissions": {
            "messages_enabled": messages_enabled,
            "calls_enabled": user_allows_calls,
            "video_calls_enabled": user_allows_video_calls,
            "media_enabled": user_allows_media,
            "enable_messages": messages_enabled,
            "enable_calls": user_allows_calls,
            "enable_video_calls": user_allows_video_calls,
            "enable_media": user_allows_media,
            "can_message": messages_enabled,
            "can_call": user_allows_calls,
            "can_video_call": user_allows_video_calls,
            "can_media": user_allows_media,
            "call_status": call_status,
            "video_call_status": video_call_status,
            "media_status": media_status,
            "other_allows_calls": other_allows_calls,
            "other_allows_video_calls": other_allows_video_calls,
            "other_allows_media": other_allows_media,
            "other_asked_calls": other_asked_calls,
            "other_asked_video_calls": other_asked_video_calls,
            "other_asked_media": other_asked_media,
            "user_asked_calls": user_asked_calls,
            "user_asked_video_calls": user_asked_video_calls,
            "user_asked_media": user_asked_media,
            "connection_source": connection_source,
            "is_exi_id_only": connection_source == "exi_id",
            "show_exi_restrictions": connection_source == "exi_id",
        },
        "new_chat_sheet": new_chat_sheet,
        "calls_media_sheet": calls_media_sheet,
    }


def get_recipient_profile_card(target_user, requesting_user=None, conversation_id=None, request=None):
    """
    Builds the rich Profile Card modal matching Image 3:
    - Large rounded square avatar
    - Full Name: 'Kabir Mehta'
    - Handle: '@kabir.m'
    - Occupation: 'PRODUCT DESIGNER'
    - Location: '📍 Pune'
    - Quote/Bio: '“Sketching interfaces between chai breaks.”'
    - Buttons: 'Chat', 'Share'
    """
    from accounts.user_preferences import get_section_preferences
    from accounts.utils import visible_profile_fields

    card_prefs = get_section_preferences(target_user.id, "exi_card") or {}
    prof_prefs = get_section_preferences(target_user.id, "profile") or {}

    # The owner's Profile & EXI Card choices, for this viewer (blocked
    # viewers see none of it). A hidden field is still sent, empty, so the
    # app knows it is hidden rather than left out, and doesn't fill it in
    # from an older copy.
    is_self = requesting_user is not None and requesting_user.id == target_user.id
    visible = (
        {"profile_photo": True, "exi_id": True, "bio": True, "profession": True, "location": True}
        if is_self or requesting_user is None
        else visible_profile_fields(target_user, requesting_user)
    )

    full_name = target_user.full_name or getattr(target_user, "display_name", "") or target_user.username
    display_name = target_user.display_name or full_name

    show_exi_id = visible.get("exi_id", True)
    username = (target_user.username or "") if show_exi_id else ""
    # The exi ID they picked (`@madhu.exi`), else their server one: never
    # the placeholder username (their phone or email) save() fills in.
    handle = target_user.public_handle if show_exi_id else ""

    photo_url = None
    if getattr(target_user, "profile_photo", None) and visible.get("profile_photo", True):
        try:
            photo_url = request.build_absolute_uri(target_user.profile_photo.url) if request else target_user.profile_photo.url
        except Exception:
            photo_url = str(target_user.profile_photo)

    occupation = ""
    if visible.get("profession", True):
        occupation = (
            prof_prefs.get("designation")
            or prof_prefs.get("profession")
            or prof_prefs.get("occupation")
            or prof_prefs.get("headline")
            or card_prefs.get("occupation")
            or card_prefs.get("headline")
            or ""
        )

    location = ""
    if visible.get("location", True):
        location = prof_prefs.get("location") or prof_prefs.get("city") or card_prefs.get("location") or ""

    bio = ""
    if visible.get("bio", True):
        bio = target_user.bio or target_user.status_message or prof_prefs.get("bio") or card_prefs.get("custom_tagline") or ""

    cid_str = str(conversation_id) if conversation_id else ""
    chat_action_url = f"/api/chats/{cid_str}/" if cid_str else f"/api/chats/start/"
    share_url = request.build_absolute_uri(f"/api/profile/card/{target_user.exi_id}/") if request else f"/api/profile/card/{target_user.exi_id}/"

    location_label = f"📍 {location}" if location else ""

    # People reach each other on exi by connecting, not by number: phone and
    # email go to the owner only. Sent as null otherwise, so the app knows
    # they are hidden and drops any copy it held.
    from accounts.utils import is_user_blocked

    blocked = (
        not is_self
        and requesting_user is not None
        and is_user_blocked(target_user, requesting_user)
    )
    phone = ((target_user.phone or "").strip() or None) if is_self else None
    email = ((target_user.email or "").strip() or None) if is_self else None

    # Who they are to this viewer: their business while they speak as it.
    # The personal fields above stay as they are (older apps read them);
    # the app draws the business card from `identity` and `business`.
    from accounts import business_card

    biz_prefs = get_section_preferences(target_user.id, "business") or {}
    business = None if blocked else business_card.presented_business_block(
        request, target_user, biz_prefs, viewer_is_owner=is_self,
    )
    if business is not None and not is_self and requesting_user is not None:
        # "9 you know · Recommend" on the card opened from the chat: the
        # same viewer-specific block the public business page carries.
        from accounts.endorsements import known_recommenders_for

        business["known_recommenders"] = known_recommenders_for(request, requesting_user, target_user)
    identity = (
        business_card.presented_identity(request, target_user, biz_prefs)
        if business is not None
        else {"kind": "personal"}
    )

    return {
        "user_id": target_user.id,
        "conversation_id": cid_str,
        "is_business": business is not None,
        "identity": identity,
        "business": business,
        "full_name": full_name,
        "display_name": display_name,
        "username": username or None,
        "handle": handle or None,
        "chosen_exi_id": target_user.chosen_exi_id if show_exi_id else None,
        "exi_id": target_user.exi_id if show_exi_id else None,
        "profile_photo": photo_url,
        "occupation": occupation.upper() if occupation else "",
        "headline": occupation.upper() if occupation else "",
        "location": location,
        "location_label": location_label,
        "bio": bio,
        "quote": f"“{bio}”" if bio else "",
        "phone": phone,
        "email": email,
        "actions": [
            {
                "id": "chat",
                "label": "Chat",
                "icon": "message",
                "action_url": chat_action_url,
            },
            {
                "id": "share",
                "label": "Share",
                "icon": "share",
                "share_url": share_url,
            },
        ],
    }


def check_chat_message_permission(conversation_id, user_id):
    """
    Checks if message sending is permitted in this chat.
    Returns (allowed: bool, detail: str or None).
    """
    from chats.models import Conversation

    # Check sender permissions
    sender_perms = get_chat_permissions(conversation_id, user_id)
    if not sender_perms.get("messages_enabled", True):
        return False, "Messages are disabled for this chat."

    try:
        conv = Conversation.objects.prefetch_related("participants").get(id=conversation_id)
        # In a direct conversation, if recipient has disabled messages, block sending
        if conv.type == "direct":
            other = conv.participants.exclude(id=user_id).first()
            if other:
                other_perms = get_chat_permissions(conversation_id, other.id)
                if not other_perms.get("messages_enabled", True):
                    return False, "Messages are disabled for this chat."
    except Exception:
        pass

    return True, None


def check_chat_call_permission(conversation_id, caller_id, callee_id=None, call_type="voice"):
    """
    Checks if calling (voice or video) is permitted in this chat.
    Returns (allowed: bool, detail: str or None).

    Calls are directional: a participant's `calls_enabled` is what *they*
    let the other person do ("let them call you"). Only the callee's grant
    decides whether the caller may ring them; the caller's own switch only
    governs being rung back. This is the rule the connection flow already
    shows as "Outgoing only" / "Incoming only", and the one the app
    enforces before dialling.

    Requiring the caller's own grant too meant a first-contact (exi ID)
    user who kept "messages only" could never place a call, even after the
    other person allowed them, while still receiving calls.
    """
    from chats.models import Conversation

    perm_key = "video_calls_enabled" if str(call_type).lower() == "video" else "calls_enabled"
    err_label = "Video calls" if perm_key == "video_calls_enabled" else "Voice calls"

    if callee_id is None:
        try:
            conv = Conversation.objects.prefetch_related("participants").get(id=conversation_id)
            if conv.type == "direct":
                other = conv.participants.exclude(id=caller_id).first()
                if other:
                    callee_id = other.id
        except Exception:
            pass

    if callee_id:
        callee_perms = get_chat_permissions(conversation_id, callee_id)
        if not callee_perms.get(perm_key, True):
            return False, f"{err_label} are disabled for this chat."

    return True, None


def check_chat_media_permission(conversation_id, user_id):
    """
    Checks if media sharing is permitted in this chat.
    Returns (allowed: bool, detail: str or None).
    """
    from chats.models import Conversation

    user_perms = get_chat_permissions(conversation_id, user_id)
    if not user_perms.get("media_enabled", True):
        return False, "Media is disabled for this chat."

    try:
        conv = Conversation.objects.prefetch_related("participants").get(id=conversation_id)
        if conv.type == "direct":
            other = conv.participants.exclude(id=user_id).first()
            if other:
                other_perms = get_chat_permissions(conversation_id, other.id)
                if not other_perms.get("media_enabled", True):
                    return False, "Media is disabled for this chat."
    except Exception:
        pass

    return True, None


def get_saved_contact_connection(owner_id, target_user):
    """Return saved contact dict for target_user from owner's contacts preference, if any."""
    from accounts.models import normalize_phone
    from accounts.user_preferences import get_section_preferences

    prefs = get_section_preferences(owner_id, "contacts") or {}
    contact_list = prefs.get("contact_list", []) or []
    target_id = getattr(target_user, "id", None)
    target_exi = (getattr(target_user, "exi_id", "") or "").strip().lower()
    target_phone = normalize_phone(getattr(target_user, "phone", "") or "")

    for item in contact_list:
        if not isinstance(item, dict):
            continue
        if target_id and item.get("matched_user_id") == target_id:
            return item
        item_exi = (item.get("exi_id") or "").strip().lower()
        if target_exi and item_exi and item_exi == target_exi:
            return item
        item_phone = normalize_phone(item.get("phone_number") or "")
        if target_phone and item_phone and item_phone == target_phone:
            return item
    return None


def sync_contact_permissions_to_direct_chat(user, other_user, *, source="exi_id", permissions=None):
    """If a direct conversation already exists between user and other_user, apply permissions to it."""
    from chats.models import Conversation

    conv = (
        Conversation.objects.filter(type="direct", participants=user)
        .filter(participants=other_user)
        .distinct()
        .first()
    )
    if not conv:
        return None

    other_saved = get_saved_contact_connection(other_user.id, user)
    other_perms = other_saved.get("permissions") if isinstance(other_saved, dict) else None
    apply_contact_connection_permissions(
        conv.id,
        user.id,
        other_user.id,
        source=source,
        user_permissions=permissions,
        other_permissions=other_perms,
    )
    return conv.id


def refresh_direct_chat_connection_state(user, other_user):
    """
    Re-evaluate whether `user` and `other_user` have a saved phone-number contact
    relationship; upgrade their existing direct chat to 'phone' (full access, no EXI
    restrictions) or revert to 'exi_id' when no saved phone contact remains.
    Never creates a duplicate conversation.
    """
    from chats.models import Conversation

    conv = (
        Conversation.objects.filter(type="direct", participants=user)
        .filter(participants=other_user)
        .distinct()
        .first()
    )
    if not conv:
        return None

    my_saved = get_saved_contact_connection(user.id, other_user)
    other_saved = get_saved_contact_connection(other_user.id, user)

    my_has_phone = bool(isinstance(my_saved, dict) and (my_saved.get("phone_number") or "").strip())
    other_has_phone = bool(isinstance(other_saved, dict) and (other_saved.get("phone_number") or "").strip())

    if my_has_phone or other_has_phone:
        apply_contact_connection_permissions(
            conv.id,
            user.id,
            other_user.id,
            source="phone",
            user_permissions=dict(DEFAULT_PERMISSIONS),
            other_permissions=dict(DEFAULT_PERMISSIONS),
        )
    else:
        my_perms = my_saved.get("permissions") if isinstance(my_saved, dict) else dict(EXI_ID_DEFAULT_PERMISSIONS)
        other_perms = other_saved.get("permissions") if isinstance(other_saved, dict) else dict(EXI_ID_DEFAULT_PERMISSIONS)
        apply_contact_connection_permissions(
            conv.id,
            user.id,
            other_user.id,
            source="exi_id",
            user_permissions=my_perms,
            other_permissions=other_perms,
        )
    return conv.id
