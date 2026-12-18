import io
import json
import logging
import math
import os
import secrets
import uuid
from datetime import datetime

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

OFFER_HELP_DIR = os.path.join(settings.BASE_DIR, "data", "offer_help")
GIVEAWAYS_DIR = os.path.join(settings.BASE_DIR, "data", "giveaways")
os.makedirs(OFFER_HELP_DIR, exist_ok=True)
os.makedirs(GIVEAWAYS_DIR, exist_ok=True)

HELP_CATEGORIES = (
    "errands", "tech", "tutoring", "medical", "transport", "fuel_bike", "blood",
    "home_repair", "food", "lost_found", "pets", "care", "moving", "other",
)
# A category someone typed themselves: "other", with their name for it.
MAX_CATEGORY_LABEL = 30
HELP_URGENCIES = ("flexible", "today", "soon", "now")
HELP_STATUSES = ("open", "in_progress", "completed", "cancelled")
GIVEAWAY_ELIGIBILITY = ("everyone", "contacts", "group")
# "raffle" is a prize draw; "item" is one thing a neighbour hands on for free
# (the app's Give Away board).
GIVEAWAY_KINDS = ("raffle", "item")
ITEM_CATEGORIES = (
    "books", "clothes", "electronics", "home", "toys", "baby", "sports",
    "stationery", "food", "plants", "medical", "pets", "bags", "other",
)
ITEM_STATUSES = ("active", "given")

MAX_HELP_PHOTOS = 4
MAX_PHOTO_BYTES = 10 * 1024 * 1024
PHOTO_EDGE = 2048
BOARD_LIMIT = 200


def _read_json(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _list_dir_records(directory):
    if not os.path.exists(directory):
        return []
    items = []
    for fname in os.listdir(directory):
        if fname.endswith(".json"):
            rec = _read_json(os.path.join(directory, fname))
            if isinstance(rec, dict):
                items.append(rec)
    items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return items


# ---------------------------------------------------------------------------
# Shared by both boards: position, photos, people
# ---------------------------------------------------------------------------

def parse_position(data):
    """``(lat, lng)`` from ``lat``/``lng`` in [data], or None when either is
    missing or not a real place."""
    try:
        lat, lng = float(data.get("lat")), float(data.get("lng"))
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):  # also refuses NaN
        return None
    return lat, lng


def distance_km(a, b):
    """Kilometres between two positions to one decimal, or None."""
    if not a or not b:
        return None
    lat1, lng1, lat2, lng2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    )
    return round(6371.0 * 2 * math.asin(min(1.0, math.sqrt(h))), 1)


def category_label(data, category):
    """The poster's own name for a category that isn't on the list."""
    if category != "other":
        return ""
    return " ".join(str(data.get("category_label") or "").split())[:MAX_CATEGORY_LABEL]


def _truthy(value):
    return str(value).strip().lower() in ("true", "1", "yes")


def save_photos(files, limit):
    """Stores uploaded photos; returns ``(storage paths, error)``.

    Each is decoded and written again as JPEG. That proves it is a picture,
    and drops its EXIF data: strangers see these photos, and a phone puts the
    exact spot a picture was taken in there.
    """
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    from PIL import Image, ImageOps

    files = list(files)
    if len(files) > limit:
        return None, f"Up to {limit} photo{'' if limit == 1 else 's'} can be added."
    ready = []
    for f in files:
        if (getattr(f, "size", 0) or 0) > MAX_PHOTO_BYTES:
            return None, "This photo is too large (max 10 MB)."
        try:
            with Image.open(f) as raw:
                image = ImageOps.exif_transpose(raw).convert("RGB")
            image.thumbnail((PHOTO_EDGE, PHOTO_EDGE))
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=84, optimize=True)
        except Exception:
            return None, "This photo can't be read. Try another one."
        ready.append(out.getvalue())
    return [
        default_storage.save(f"community/{uuid.uuid4().hex}.jpg", ContentFile(b))
        for b in ready
    ], None


def _delete_photos(rec):
    from django.core.files.storage import default_storage

    for path in rec.get("photos") or []:
        try:
            default_storage.delete(path)
        except Exception:
            logger.warning("community photo not deleted: %s", path, exc_info=True)


def _blocked(user, other_id):
    from .endorsements import _blocked_between

    return other_id in _blocked_between(user, [other_id])


def _without_blocked(items, user, owner_key):
    from .endorsements import _blocked_between

    owners = {i.get(owner_key) for i in items} - {user.id, None}
    blocked = _blocked_between(user, list(owners))
    return [i for i in items if i.get(owner_key) not in blocked]


def _name(user):
    return user.display_name or user.full_name or user.username


class Viewer:
    """Who is looking, and from where. Turns stored records into what that
    person may see: distances rather than positions, photos as links, and
    each poster's current name and face."""

    def __init__(self, user, request=None, position=None):
        self.user = user
        self.request = request
        self.position = position
        self._people = {}
        self._cards = {}

    def load(self, ids):
        from django.contrib.auth import get_user_model

        missing = {i for i in ids if i is not None} - set(self._people)
        if missing:
            for u in get_user_model().objects.filter(id__in=missing):
                self._people[u.id] = u

    def person(self, user_id, fallback=""):
        from .utils import get_profile_photo_url, visible_profile_fields

        if user_id not in self._cards:
            self.load([user_id])
            u = self._people.get(user_id)
            avatar = None
            if u is not None and (
                u.id == self.user.id
                or visible_profile_fields(u, self.user)["profile_photo"]
            ):
                avatar = get_profile_photo_url(u, self.request)
            self._cards[user_id] = {
                "name": _name(u) if u is not None else fallback,
                "avatar_url": avatar,
            }
        return self._cards[user_id]

    def photos(self, rec):
        from exi_chat_backend.media_storage import media_url

        urls = [media_url(p, self.request) for p in rec.get("photos") or []]
        return [u for u in urls if u]

    def distance_to(self, rec):
        return distance_km(self.position, rec.get("position"))


def _notify(recipient_id, sender, title, body, data):
    """In-app and push notification; opens the chat with [sender] in the app.
    Never raises: the action it reports has already been saved."""
    try:
        from django.contrib.auth import get_user_model
        from chats.utils import create_notification

        recipient = get_user_model().objects.filter(id=recipient_id).first()
        if recipient:
            create_notification(
                recipient=recipient,
                sender=sender,
                notification_type="system",
                title=title[:120],
                body=body[:255],
                data={**data, "sender_exi_id": sender.exi_id or ""},
            )
    except Exception:
        logger.exception("community notification failed")


# ---------------------------------------------------------------------------
# Offer Help
# ---------------------------------------------------------------------------

def present_help_offer(rec, viewer):
    """[rec] as [viewer] may see it."""
    me = viewer.user.id
    mine = rec.get("creator_id") == me
    responders = rec.get("responders") or []
    who = viewer.person(rec.get("creator_id"), rec.get("creator_name", ""))
    out = {k: v for k, v in rec.items() if k not in ("position", "photos")}
    out["responders"] = [
        {k: v for k, v in r.items() if k != "position"} for r in responders
    ]
    out.update(
        creator_name=who["name"],
        creator_avatar_url=who["avatar_url"],
        photo_urls=viewer.photos(rec),
        distance_km=viewer.distance_to(rec),
        urgency=rec.get("urgency"),
        is_urgent=rec.get("urgency") == "now",
        is_mine=mine,
        has_responded=any(r.get("user_id") == me for r in responders),
        accepted_helper_id=rec.get("accepted_helper_id"),
    )
    return out


def help_offer_helpers(rec, viewer):
    """The people who offered to help on [rec], for its "Requests" sheet.

    The person who asked sees everyone still in the running, with what helps
    them choose. Anyone else sees only their own offer.
    """
    from chats.models import Report

    from .endorsements import _blocked_between, known_people

    me = viewer.user.id
    owner = rec.get("creator_id") == me
    rows = [
        r for r in rec.get("responders") or []
        if r.get("status") != "declined" and (owner or r.get("user_id") == me)
    ]
    ids = [r["user_id"] for r in rows]
    blocked = _blocked_between(viewer.user, ids)
    viewer.load(ids)

    completed = {}
    for item in _list_dir_records(OFFER_HELP_DIR) if rows else []:
        if item.get("status") == "completed" and item.get("accepted_helper_id"):
            uid = item["accepted_helper_id"]
            completed[uid] = completed.get(uid, 0) + 1
    mine = set(known_people(viewer.user)) if owner and rows else set()

    out = []
    for r in rows:
        uid = r["user_id"]
        helper = viewer._people.get(uid)
        if uid in blocked or helper is None:
            continue
        mutual = 0
        if owner:
            mutual = len((mine & set(known_people(helper))) - {me, uid})
        out.append({
            "user_id": uid,
            **viewer.person(uid),
            "message": r.get("message", ""),
            "responded_at": r.get("responded_at"),
            "accepted": rec.get("accepted_helper_id") == uid,
            # How far they were from the person asking when they offered.
            "distance_km": distance_km(r.get("position"), rec.get("position")),
            # Phone numbers are proven by OTP at sign-up.
            "is_verified": bool(helper.phone),
            "completed_helps": completed.get(uid, 0),
            "mutual_contacts": mutual,
            "unresolved_reports": Report.objects.filter(
                reported_user_id=uid, status="pending"
            ).count() if owner else 0,
        })
    return out


def decide_help_responder(offer_id, user, responder_id, action):
    """The person who asked takes ([action] ``accept``) or turns down
    (``decline``) someone's offer to help."""
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    rec = _read_json(path)
    if not rec:
        return None, "Offer not found.", 404
    if rec.get("creator_id") != user.id:
        return None, "Only the person who asked can do this.", 403
    if action not in ("accept", "decline"):
        return None, "action must be 'accept' or 'decline'.", 400
    if rec.get("status") not in ("open", "in_progress"):
        return None, "This request is already closed.", 400
    row = next(
        (r for r in rec.get("responders") or [] if str(r.get("user_id")) == str(responder_id)),
        None,
    )
    if row is None:
        return None, "This person hasn't offered to help.", 404

    uid = row["user_id"]
    newly_accepted = action == "accept" and rec.get("accepted_helper_id") != uid
    if action == "accept":
        row["status"] = "accepted"
        rec["accepted_helper_id"] = uid
        rec["status"] = "in_progress"
    else:
        row["status"] = "declined"
        if rec.get("accepted_helper_id") == uid:
            rec["accepted_helper_id"] = None
            rec["status"] = "open"
    rec["updated_at"] = timezone.now().isoformat()
    _write_json(path, rec)

    if newly_accepted:
        _notify(
            uid,
            user,
            "Your help was accepted",
            f"{_name(user)} accepted your help with '{rec['title']}'.",
            {"type": "offer_help_accepted", "offer_id": offer_id},
        )
    return rec, None, 200

def create_help_offer(user, data, photos=()):
    title = (data.get("title") or "").strip()
    if not title:
        return None, "Title is required."

    category = str(data.get("category") or "other").strip().lower()
    if category not in HELP_CATEGORIES:
        category = "other"
    urgency = str(data.get("urgency") or "").strip().lower()
    if urgency not in HELP_URGENCIES:
        urgency = "now" if _truthy(data.get("is_urgent")) else None

    paths, err = save_photos(photos, MAX_HELP_PHOTOS)
    if err:
        return None, err

    now_iso = timezone.now().isoformat()
    offer_id = str(uuid.uuid4())
    record = {
        "id": offer_id,
        "creator_id": user.id,
        "creator_name": user.display_name or user.full_name or user.username,
        "title": title[:150],
        "description": str(data.get("description") or "").strip()[:2000],
        "category": category,
        "category_label": category_label(data, category),
        "city": str(data.get("city") or "").strip()[:100],
        "location": str(data.get("location") or "").strip()[:255],
        "position": parse_position(data),
        "urgency": urgency,
        "photos": paths,
        "status": "open",
        "accepted_helper_id": None,
        "responders": [],
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    _write_json(os.path.join(OFFER_HELP_DIR, f"{offer_id}.json"), record)
    return record, None


def get_help_offer(offer_id):
    return _read_json(os.path.join(OFFER_HELP_DIR, f"{offer_id}.json"))


def list_help_offers(user, *, category=None, city=None, q=None, mine=False, board=False):
    """Newest first. With [board], only what belongs on the app's board: open
    requests, plus the user's own until they are closed."""
    items = _without_blocked(_list_dir_records(OFFER_HELP_DIR), user, "creator_id")
    if board:
        items = [
            i for i in items
            if i.get("status") == "open"
            or (i.get("status") == "in_progress" and i.get("creator_id") == user.id)
        ]
    out = []
    for item in items:
        if mine and item.get("creator_id") != user.id:
            continue
        if category and item.get("category") != category.strip().lower():
            continue
        if city and city.strip().lower() not in (item.get("city") or "").lower():
            continue
        if q:
            ql = q.strip().lower()
            if ql not in (item.get("title") or "").lower() and ql not in (item.get("description") or "").lower():
                continue
        out.append(item)
    return out[:BOARD_LIMIT] if board else out


def update_help_offer(offer_id, user, data):
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    rec = _read_json(path)
    if not rec:
        return None, "Offer not found.", 404
    if rec.get("creator_id") != user.id:
        return None, "Only the creator can update this offer.", 403

    if "title" in data and str(data["title"]).strip():
        rec["title"] = str(data["title"]).strip()[:150]
    if "description" in data:
        rec["description"] = str(data["description"] or "").strip()[:2000]
    if "category" in data and str(data["category"]).strip().lower() in HELP_CATEGORIES:
        rec["category"] = str(data["category"]).strip().lower()
        rec["category_label"] = category_label(data, rec["category"])
    if "city" in data:
        rec["city"] = str(data["city"] or "").strip()[:100]
    if "location" in data:
        rec["location"] = str(data["location"] or "").strip()[:255]
    if "status" in data and str(data["status"]).strip().lower() in HELP_STATUSES:
        rec["status"] = str(data["status"]).strip().lower()

    rec["updated_at"] = timezone.now().isoformat()
    _write_json(path, rec)
    return rec, None, 200


def delete_help_offer(offer_id, user):
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    rec = _read_json(path)
    if not rec:
        return False, "Offer not found.", 404
    if rec.get("creator_id") != user.id:
        return False, "Only the creator can delete this offer.", 403
    os.remove(path)
    _delete_photos(rec)
    return True, "Offer deleted.", 200


def respond_help_offer(offer_id, user, message="", position=None):
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    rec = _read_json(path)
    if not rec or _blocked(user, rec.get("creator_id")):
        return None, "Offer not found.", 404
    if rec.get("creator_id") == user.id:
        return None, "Cannot respond to your own offer.", 400
    if rec.get("status") not in ("open", "in_progress"):
        return None, "This offer is no longer open.", 400

    responders = rec.setdefault("responders", [])
    if not any(r.get("user_id") == user.id for r in responders):
        responders.append({
            "user_id": user.id,
            "name": user.display_name or user.full_name or user.username,
            "message": str(message or "").strip()[:500],
            "position": position,
            "responded_at": timezone.now().isoformat(),
        })
        rec["updated_at"] = timezone.now().isoformat()
        _write_json(path, rec)

        _notify(
            rec["creator_id"],
            user,
            "New response to your help offer",
            f"{_name(user)} responded to '{rec['title']}'.",
            {"type": "offer_help_response", "offer_id": offer_id},
        )

    return rec, None, 200


# ---------------------------------------------------------------------------
# Giveaway
# ---------------------------------------------------------------------------

def present_giveaway(rec, viewer):
    """[rec] as [viewer] may see it."""
    me = viewer.user.id
    entered = rec.get("participants") or []
    who = viewer.person(rec.get("host_id"), rec.get("host_name", ""))
    out = {k: v for k, v in rec.items() if k not in ("position", "photos")}
    out.update(
        kind=rec.get("kind") or "raffle",
        host_name=who["name"],
        host_avatar_url=who["avatar_url"],
        photo_urls=viewer.photos(rec),
        distance_km=viewer.distance_to(rec),
        is_mine=rec.get("host_id") == me,
        entry_count=len(entered),
        has_entered=me in entered,
    )
    return out


def update_giveaway_status(giveaway_id, user, new_status):
    """Marks an item as given away, or available again."""
    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    rec = _read_json(path)
    if not rec:
        return None, "Giveaway not found.", 404
    if rec.get("host_id") != user.id:
        return None, "Only the host can update this giveaway.", 403
    if rec.get("kind") != "item":
        return None, "Only items can be marked as given.", 400
    new_status = str(new_status or "").strip().lower()
    if new_status not in ITEM_STATUSES:
        return None, "status must be 'active' or 'given'.", 400
    rec["status"] = new_status
    _write_json(path, rec)
    return rec, None, 200


def create_giveaway(user, data, photos=()):
    kind = str(data.get("kind") or "raffle").strip().lower()
    if kind not in GIVEAWAY_KINDS:
        return None, "kind must be 'raffle' or 'item'."
    title = (data.get("title") or "").strip()
    prize = (data.get("prize") or "").strip()
    if kind == "item":
        prize = prize or title
    if not title:
        return None, "Title is required."
    if not prize:
        return None, "Prize is required."

    try:
        winner_count = int(data.get("winner_count", 1))
        if winner_count < 1:
            raise ValueError()
    except (TypeError, ValueError):
        return None, "winner_count must be at least 1."

    eligibility = str(data.get("eligibility") or "everyone").strip().lower()
    if eligibility not in GIVEAWAY_ELIGIBILITY:
        eligibility = "everyone"

    ends_at = data.get("ends_at")
    if ends_at:
        try:
            dt = datetime.fromisoformat(str(ends_at).replace("Z", "+00:00"))
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt)
            if dt <= timezone.now():
                return None, "ends_at must be in the future."
            ends_at = dt.isoformat()
        except ValueError:
            return None, "Invalid ends_at datetime."

    photos = list(photos)
    if kind == "item" and not photos:
        return None, "Add a photo of the item."
    paths, err = save_photos(photos, 1)
    if err:
        return None, err
    category = str(data.get("category") or "").strip().lower()
    if category not in ITEM_CATEGORIES:
        category = "other"

    now_iso = timezone.now().isoformat()
    giveaway_id = str(uuid.uuid4())
    record = {
        "id": giveaway_id,
        "host_id": user.id,
        "host_name": user.display_name or user.full_name or user.username,
        "title": title[:150],
        "description": str(data.get("description") or "").strip()[:2000],
        "prize": prize[:200],
        "winner_count": winner_count,
        "eligibility": eligibility,
        "conversation_id": str(data["conversation_id"]) if data.get("conversation_id") else None,
        "ends_at": ends_at,
        "kind": kind,
        "category": category,
        "category_label": category_label(data, category),
        "condition": str(data.get("condition") or "").strip()[:40],
        "location": str(data.get("location") or "").strip()[:255],
        "position": parse_position(data),
        "photos": paths,
        "participants": [],
        "winners": [],
        "status": "active",
        "created_at": now_iso,
        "drawn_at": None,
    }
    _write_json(os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json"), record)
    return record, None


def get_giveaway(giveaway_id):
    return _read_json(os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json"))


def list_giveaways(user, *, status_filter=None, mine=False, chat_id=None, kind=None):
    items = _without_blocked(_list_dir_records(GIVEAWAYS_DIR), user, "host_id")
    if kind:
        items = [i for i in items if (i.get("kind") or "raffle") == kind.strip().lower()]
    out = []
    for item in items:
        if mine and item.get("host_id") != user.id:
            continue
        if status_filter and item.get("status") != status_filter.strip().lower():
            continue
        if chat_id and item.get("conversation_id") != str(chat_id):
            continue
        out.append(item)
    return out[:BOARD_LIMIT] if kind == "item" else out


def delete_giveaway(giveaway_id, user):
    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    rec = _read_json(path)
    if not rec:
        return False, "Giveaway not found.", 404
    if rec.get("host_id") != user.id:
        return False, "Only the host can delete this giveaway.", 403
    os.remove(path)
    _delete_photos(rec)
    return True, "Giveaway deleted.", 200


def enter_giveaway(giveaway_id, user):
    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    rec = _read_json(path)
    if not rec or _blocked(user, rec.get("host_id")):
        return None, "Giveaway not found.", 404
    if rec.get("status") != "active":
        return None, "This giveaway is no longer active.", 400
    if rec.get("host_id") == user.id:
        return None, "Host cannot enter their own giveaway.", 400

    ends_at = rec.get("ends_at")
    if ends_at:
        try:
            dt = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt)
            if dt <= timezone.now():
                return None, "This giveaway has already ended.", 400
        except Exception:
            pass

    participants = rec.setdefault("participants", [])
    if user.id not in participants:
        participants.append(user.id)
        _write_json(path, rec)
        if rec.get("kind") == "item":
            _notify(
                rec["host_id"],
                user,
                "Someone needs your item",
                f"{_name(user)} asked for '{rec['title']}'.",
                {"type": "giveaway_request", "giveaway_id": giveaway_id},
            )
    return rec, None, 200


def draw_giveaway_winners(giveaway_id, user):
    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    rec = _read_json(path)
    if not rec:
        return None, "Giveaway not found.", 404
    if rec.get("host_id") != user.id:
        return None, "Only the host can draw winners.", 403
    if rec.get("status") != "active":
        return None, "Winners have already been drawn or giveaway is closed.", 400

    if rec.get("kind") == "item":
        return None, "Items are handed over, not drawn.", 400

    participants = rec.get("participants") or []
    if not participants:
        return None, "No participants have entered this giveaway yet.", 400

    count = min(int(rec.get("winner_count", 1)), len(participants))
    winners = secrets.SystemRandom().sample(participants, count)
    rec["winners"] = winners
    rec["status"] = "drawn"
    rec["drawn_at"] = timezone.now().isoformat()
    _write_json(path, rec)

    try:
        from django.contrib.auth import get_user_model
        from chats.utils import create_notification

        User = get_user_model()
        for winner in User.objects.filter(id__in=winners):
            create_notification(
                recipient=winner,
                sender=user,
                notification_type="system",
                title="You won a giveaway!",
                body=f"Congratulations! You won '{rec['prize']}' in '{rec['title']}'.",
                data={"type": "giveaway_won", "giveaway_id": giveaway_id},
            )
    except Exception:
        pass

    return rec, None, 200
