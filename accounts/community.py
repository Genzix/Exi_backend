import fcntl
import io
import json
import logging
import math
import os
import secrets
import uuid
from contextlib import contextmanager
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
# Who may see a request: the poster's friends (people they know both ways,
# see endorsements.known_people), friends of those friends, or anyone on exi.
HELP_AUDIENCES = ("friends", "friends_of_friends", "everyone")
# How far from the poster a request reaches, in km. None: any distance.
MAX_REACH_KM = 100
# The full address is private and free text: long enough for any real one.
MAX_ADDRESS = 1000
# What strangers see of how far a request is, until it's theirs to know.
COARSE_KM = 1.0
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
MAX_ITEM_PHOTOS = 4
MAX_PHOTO_BYTES = 10 * 1024 * 1024
PHOTO_EDGE = 2048
BOARD_LIMIT = 200
MAX_ANSWER_MESSAGE = 500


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


@contextmanager
def _locked(directory):
    """Holds [directory]'s posts still between reading one and writing it, so
    two people answering the same post at once are both kept. Keep it short,
    never nest it, and notify after it."""
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, ".lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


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


class BoardFilters:
    """What someone narrowed a board to. Several choices of one kind widen it
    (errands *or* medical); different kinds narrow it together.

    Read from the query: ``category``, ``urgency`` and ``status`` take several
    values, repeated or comma separated. ``category_label`` (a poster's own
    category) and ``condition`` are free text, so they are only repeated.
    ``radius_km`` needs the caller's ``lat``/``lng``. ``circle`` (one of
    HELP_AUDIENCES) keeps posts by people that close to the caller: their
    friends, or friends and friends of friends; ``everyone`` is no filter.
    Anything unreadable is ignored, the way a missing position is.
    """

    def __init__(self, params, position=None):
        self.categories = self._codes(params, "category")
        self.labels = self._texts(params, "category_label")
        self.urgencies = self._codes(params, "urgency")
        self.conditions = self._texts(params, "condition")
        self.statuses = self._codes(params, "status")
        self.position = position
        self.radius_km = self._radius(params.get("radius_km"))
        circle = str(params.get("circle") or "").strip().lower()
        self.circle = circle if circle in ("friends", "friends_of_friends") else None
        self._circles = {}

    @staticmethod
    def _texts(params, key):
        return {" ".join(v.split()).casefold() for v in params.getlist(key) if v.strip()}

    @staticmethod
    def _codes(params, key):
        values = (v for raw in params.getlist(key) for v in raw.split(","))
        return {v.strip().lower() for v in values if v.strip()}

    @staticmethod
    def _radius(value):
        try:
            km = float(value)
        except (TypeError, ValueError):
            return None
        return km if math.isfinite(km) and km > 0 else None

    def _category(self, rec):
        if not self.categories and not self.labels:
            return True
        return (
            rec.get("category") in self.categories
            or (rec.get("category_label") or "").casefold() in self.labels
        )

    def _near(self, rec, mine):
        # Your own posts always show, and so does one whose distance isn't
        # known: leaving it out would claim it is far away.
        if mine or self.radius_km is None:
            return True
        km = distance_km(self.position, rec.get("position"))
        return km is None or km <= self.radius_km

    def _known(self, owner_id, user, circle=None):
        # Your own posts always show, as with distance.
        if not self.circle or owner_id == user.id:
            return True
        if circle is None:
            circle = self._circles.setdefault(user.id, Circle(user))
        return circle.knows(owner_id, self.circle)

    def allow_request(self, rec, user, circle=None):
        # Not saying how soon is the same as "whenever".
        urgency = rec.get("urgency") or "flexible"
        return (
            self._category(rec)
            and (not self.urgencies or urgency in self.urgencies)
            and self._near(rec, rec.get("creator_id") == user.id)
            and self._known(rec.get("creator_id"), user, circle)
        )

    def allow_giveaway(self, rec, user, circle=None):
        return (
            self._category(rec)
            and (not self.statuses or rec.get("status") in self.statuses)
            and (
                not self.conditions
                or (rec.get("condition") or "").casefold() in self.conditions
            )
            and self._near(rec, rec.get("host_id") == user.id)
            and self._known(rec.get("host_id"), user, circle)
        )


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


def _edit_record(path, data, files, limit, check, apply):
    """Saves an edit to the post at [path]; returns ``(record, error, status)``.

    [check] says why a record can't be edited, as ``(error, status)``, or
    None. [apply] puts the new text on it.

    Photos: ``keep_photos`` names the ones to keep (file names, comma
    separated, in order; empty keeps none) and [files] are added after them.
    Without ``keep_photos`` every photo stays.
    """
    rec = _read_json(path)
    refused = check(rec)
    if refused:
        return None, *refused

    def kept(record):
        photos = record.get("photos") or []
        if "keep_photos" not in data:
            return list(photos)
        # Only ever this post's own photos, whatever is asked for.
        own = {os.path.basename(p): p for p in photos}
        names = [n.strip() for n in str(data.get("keep_photos") or "").split(",")]
        return [own[n] for n in dict.fromkeys(names) if n in own]

    files = list(files)
    if len(kept(rec)) + len(files) > limit:
        return None, f"Up to {limit} photos can be added.", 400
    added, err = save_photos(files, limit)
    if err:
        return None, err, 400

    with _locked(os.path.dirname(path)):
        # Storing photos takes a while. Read the post again, so an offer to
        # help (or a status change) made meanwhile isn't written over.
        rec = _read_json(path)
        refused = check(rec)
        if refused is None and len(kept(rec)) + len(added) > limit:
            refused = (f"Up to {limit} photos can be added.", 400)
        if refused is None:
            before = rec.get("photos") or []
            rec["photos"] = kept(rec) + added
            apply(rec)
            rec["updated_at"] = timezone.now().isoformat()
            _write_json(path, rec)
    if refused:
        _delete_photos({"photos": added})
        return None, *refused
    # Last, so a failed save never leaves a post without its photos.
    _delete_photos({"photos": [p for p in before if p not in rec["photos"]]})
    return rec, None, 200


def _blocked(user, other_id):
    from .endorsements import _blocked_between

    return other_id in _blocked_between(user, [other_id])


def _without_blocked(items, user, owner_key):
    from .endorsements import _blocked_between

    owners = {i.get(owner_key) for i in items} - {user.id, None}
    blocked = _blocked_between(user, list(owners))
    return [i for i in items if i.get(owner_key) not in blocked]


def _page(items, limited):
    """``(items, has_more)``, cut to BOARD_LIMIT when [limited]."""
    if not limited:
        return items, False
    return items[:BOARD_LIMIT], len(items) > BOARD_LIMIT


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
        self._circle = None

    @property
    def circle(self):
        """Who this person knows, shared by the board's filters and the
        posts it shows, so each poster's friends are read once."""
        if self._circle is None:
            self._circle = Circle(self.user)
        return self._circle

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

    def exi_id(self, user_id):
        self.load([user_id])
        u = self._people.get(user_id)
        return (u.exi_id or "") if u is not None else ""

    def photos(self, rec):
        from exi_chat_backend.media_storage import media_url

        urls = [media_url(p, self.request) for p in rec.get("photos") or []]
        return [u for u in urls if u]

    def distance_to(self, rec):
        return distance_km(self.position, rec.get("position"))


def _notify(recipient_id, sender, title, body, data, push=True):
    """In-app and push notification; opens the chat with [sender] in the app.
    Without [push] it only joins the list: a chat message sent along with it
    has alerted them already. Never raises: the action it reports has already
    been saved."""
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
                send_push=push,
            )
    except Exception:
        logger.exception("community notification failed")


# People answer both boards the same way: they offer to help with a request,
# or ask for an item. Each is a row on the post ({"user_id", "message",
# "position", "status"}); the poster accepts one, and the post remembers whom.

def _answer_state(row, accepted_id):
    """``pending``, ``accepted``, ``declined``, or None without a [row]. Who
    is accepted is the post's to say, not the row's: it changes hands."""
    if row is None:
        return None
    if row.get("user_id") == accepted_id:
        return "accepted"
    return "declined" if row.get("status") == "declined" else "pending"


def _row_of(rows, user_id):
    return next((r for r in rows if str(r.get("user_id")) == str(user_id)), None)


def _standing(rows):
    """The rows of those still in the running."""
    return [r for r in rows if r.get("status") != "declined"]


def _new_row(user, message, position):
    return {
        "user_id": user.id,
        "name": _name(user),
        "message": str(message or "").strip()[:MAX_ANSWER_MESSAGE],
        "position": position,
    }


def _answer_cards(rec, rows, accepted_id, viewer, owner, chat_once_accepted=False):
    """The people in [rows] for a post's "Requests" sheet. The poster
    ([owner]) sees everyone still in the running, with what helps them
    choose. Anyone else sees only themselves.

    With [chat_once_accepted] (help requests) the poster gets someone's exi
    ID, the way to start a chat, only once they have accepted them."""
    from chats.models import Report

    from .endorsements import _blocked_between, known_people

    me = viewer.user.id
    rows = [r for r in _standing(rows) if owner or r.get("user_id") == me]
    if not rows:
        return []
    ids = [r["user_id"] for r in rows]
    blocked = _blocked_between(viewer.user, ids)
    viewer.load(ids)

    completed = {}
    for item in _list_dir_records(OFFER_HELP_DIR):
        if item.get("status") == "completed" and item.get("accepted_helper_id"):
            uid = item["accepted_helper_id"]
            completed[uid] = completed.get(uid, 0) + 1
    mine = set(known_people(viewer.user)) if owner else set()

    out = []
    for r in rows:
        uid = r["user_id"]
        person = viewer._people.get(uid)
        if uid in blocked or person is None:
            continue
        mutual = 0
        if owner:
            mutual = len((mine & set(known_people(person))) - {me, uid})
        out.append({
            "user_id": uid,
            **viewer.person(uid),
            "exi_id": (
                viewer.exi_id(uid)
                if not chat_once_accepted or uid in (accepted_id, me) else ""
            ),
            "message": r.get("message", ""),
            "responded_at": r.get("responded_at"),
            "accepted": accepted_id == uid,
            # How far they were from the post when they answered it.
            "distance_km": distance_km(r.get("position"), rec.get("position")),
            # Phone numbers are proven by OTP at sign-up.
            "is_verified": bool(person.phone),
            "completed_helps": completed.get(uid, 0),
            # Help requests only: where the poster's address stands with them.
            "address_shared": uid in (rec.get("address_shared_with") or []),
            "wants_address": uid in (rec.get("address_requests") or []),
            "mutual_contacts": mutual,
            "unresolved_reports": Report.objects.filter(
                reported_user_id=uid, status="pending"
            ).count() if owner else 0,
        })
    return out


# ---------------------------------------------------------------------------
# Offer Help
# ---------------------------------------------------------------------------

def _audience(data, default="everyone"):
    value = str(data.get("audience") or "").strip().lower()
    return value if value in HELP_AUDIENCES else default


def _reach_km(value):
    """A poster's reach in km, or None for any distance. Unreadable, zero or
    negative is "any distance"; past MAX_REACH_KM is MAX_REACH_KM."""
    try:
        km = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(km) or km <= 0:
        return None
    return min(round(km, 1), float(MAX_REACH_KM))


def _address(data):
    """The private address as typed: line breaks kept, nothing else odd."""
    text = str(data.get("address") or "").replace("\r\n", "\n").strip()
    lines = [" ".join(line.split()) for line in text.split("\n")]
    return "\n".join(line for line in lines if line)[:MAX_ADDRESS]


class Circle:
    """Who [user] knows, worked out once per request to the board: their
    friends (known both ways) and, on demand, each poster's."""

    def __init__(self, user):
        self.user = user
        self._friends = {}

    def friends(self, user_id):
        if user_id not in self._friends:
            from django.contrib.auth import get_user_model

            from .endorsements import known_people

            person = (
                self.user if user_id == self.user.id
                else get_user_model().objects.filter(id=user_id, is_active=True).first()
            )
            self._friends[user_id] = set(known_people(person)) if person else set()
        return self._friends[user_id]

    def reaches(self, owner_id, audience):
        """Whether a post by [owner_id] for [audience] reaches this user."""
        if owner_id == self.user.id or audience not in ("friends", "friends_of_friends"):
            return True
        return self.knows(owner_id, audience)

    def knows(self, owner_id, how_close):
        """Whether [owner_id] is this user's friend or, for
        ``friends_of_friends``, shares a friend with them."""
        rel = self.relation(owner_id)
        return rel in ("self", "friends") or (
            how_close == "friends_of_friends" and rel == "friends_of_friends"
        )

    def relation(self, owner_id):
        """How close [owner_id] is to this user: ``self``, ``friends``,
        ``friends_of_friends`` or ``everyone`` (nobody in common)."""
        me = self.user.id
        if owner_id == me:
            return "self"
        mine = self.friends(me)
        # Friends are known both ways, so this user's list settles it
        # without reading the poster's; theirs is read only when this user
        # has friends to share with them.
        if owner_id in mine:
            return "friends"
        if mine and self.friends(owner_id) & mine:
            return "friends_of_friends"
        return "everyone"


def _involved(rec, user_id):
    """The poster, or someone who offered and wasn't turned down: they keep
    seeing the request whatever its audience and reach."""
    if rec.get("creator_id") == user_id:
        return True
    row = _row_of(rec.get("responders") or [], user_id)
    return row is not None and row.get("status") != "declined"


def can_see_request(rec, user, position=None, circle=None):
    """Whether [user], at [position], may see request [rec]: it is for people
    like them and, when the poster set a reach, they are within it. A reach
    can't be checked without both positions; then it is left out, the way a
    poster who limited it would want."""
    if _involved(rec, user.id):
        return True
    return _within(rec, rec.get("creator_id"), user, position, circle)


def _within(rec, owner_id, user, position, circle):
    """Whether post [rec] by [owner_id] is for [user]: its audience and reach;
    see can_see_request."""
    circle = circle or Circle(user)
    if not circle.reaches(owner_id, rec.get("audience") or "everyone"):
        return False
    reach = rec.get("reach_km")
    if reach is None:
        return True
    km = distance_km(position, rec.get("position"))
    if km is None:
        return rec.get("position") is None
    return km <= reach


def _address_state(rec, user_id):
    """For someone other than the poster: ``none`` (no address on it),
    ``locked``, ``requested`` or ``shared``."""
    if not rec.get("address"):
        return "none"
    if user_id in (rec.get("address_shared_with") or []):
        return "shared"
    if user_id in (rec.get("address_requests") or []):
        return "requested"
    return "locked"


def _coarse(km):
    """A distance to the nearest COARSE_KM (never 0), so a precise one can't
    be used to find someone's door from a few places around it."""
    if km is None:
        return None
    return max(COARSE_KM, round(km / COARSE_KM) * COARSE_KM)


def present_help_offer(rec, viewer):
    """[rec] as [viewer] may see it."""
    me = viewer.user.id
    mine = rec.get("creator_id") == me
    responders = rec.get("responders") or []
    who = viewer.person(rec.get("creator_id"), rec.get("creator_name", ""))
    private = ("position", "photos", "address", "address_shared_with", "address_requests")
    out = {k: v for k, v in rec.items() if k not in private}
    # What someone wrote when offering is between them and the poster.
    out["responders"] = [
        {k: v for k, v in r.items() if k not in ("position", "chat_pending")}
        for r in responders if mine or r.get("user_id") == me
    ]
    my_offer = _answer_state(_row_of(responders, me), rec.get("accepted_helper_id"))
    address = _address_state(rec, me) if not mine else ("shared" if rec.get("address") else "none")
    km = viewer.distance_to(rec)
    out.update(
        audience=rec.get("audience") or "everyone",
        reach_km=rec.get("reach_km"),
        # How close the poster is to the viewer, for the board's filter.
        owner_circle=viewer.circle.relation(rec.get("creator_id")),
        # The poster's own, or what they chose to share with this person.
        address=rec.get("address", "") if address == "shared" else "",
        address_state=address,
        address_request_count=len(rec.get("address_requests") or []) if mine else 0,
        distance_km=km if mine or address == "shared" else _coarse(km),
        creator_name=who["name"],
        creator_avatar_url=who["avatar_url"],
        photo_urls=viewer.photos(rec),
        urgency=rec.get("urgency"),
        is_urgent=rec.get("urgency") == "now",
        is_mine=mine,
        has_responded=my_offer is not None,
        my_offer=my_offer,
        accepted_helper_id=rec.get("accepted_helper_id"),
        # The helper tapped "Help Completed"; the poster still has to confirm.
        awaiting_confirmation=(
            rec.get("status") == "in_progress" and bool(rec.get("helper_done_at"))
        ),
        response_count=len(_standing(responders)) if mine else 0,
        # The way to start a chat: only once the poster has accepted them.
        creator_exi_id=(
            viewer.exi_id(rec.get("creator_id")) if my_offer == "accepted" else ""
        ),
    )
    return out


def help_offer_helpers(rec, viewer):
    """The people who offered to help on [rec], for its "Requests" sheet."""
    return _answer_cards(
        rec, rec.get("responders") or [], rec.get("accepted_helper_id"), viewer,
        owner=rec.get("creator_id") == viewer.user.id,
        chat_once_accepted=True,
    )


def decide_help_responder(offer_id, user, responder_id, action, deliver=None):
    """The person who asked takes ([action] ``accept``) or turns down
    (``decline``) someone's offer to help.

    No chat opens before this: what the helper wrote when offering is held
    on their row, and on acceptance [deliver] (given the request and the
    row) sends it into the chat between them, once."""
    held = None
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    with _locked(OFFER_HELP_DIR):
        rec = _read_json(path)
        if not rec:
            return None, "Offer not found.", 404
        if rec.get("creator_id") != user.id:
            return None, "Only the person who asked can do this.", 403
        action = {"reject": "decline"}.get(action, action)
        if action not in ("accept", "decline"):
            return None, "action must be 'accept' or 'decline'.", 400
        if rec.get("status") not in ("open", "in_progress"):
            return None, "This request is already closed.", 400
        before = rec.get("accepted_helper_id")
        row = _row_of(rec.get("responders") or [], responder_id)
        if row is None:
            return None, "This person hasn't offered to help.", 404
        after = _decide(rec.get("responders") or [], row, before, action)
        if action == "decline":
            _forget_address(rec, row["user_id"])
        if after == row["user_id"] and row.pop("chat_pending", False):
            held = dict(row)
        rec["accepted_helper_id"] = after
        if after != before:
            rec["status"] = "in_progress" if after else "open"
            # "Help Completed" was the old helper's word, not the new one's.
            rec.pop("helper_done_at", None)
        rec["updated_at"] = timezone.now().isoformat()
        _write_json(path, rec)

    if held and deliver:
        try:
            deliver(rec, held)
        except Exception:
            logger.exception("held help offer could not be delivered")
    if after != before:
        if after:
            _notify(
                after,
                user,
                "Your help was accepted",
                f"{_name(user)} accepted your help with '{rec['title']}'.",
                {"type": "offer_help_accepted", "offer_id": offer_id},
            )
        if before:
            _notify_help_closed([before], user, rec)
    return rec, None, 200


def _decide(rows, row, accepted_id, action):
    """Puts the poster's [action] on [row]; returns who is accepted now."""
    uid = row["user_id"]
    if action == "accept":
        previous = _row_of(rows, accepted_id)
        if previous is not None:
            previous["status"] = "pending"
        row["status"] = "accepted"
        return uid
    row["status"] = "declined"
    return None if accepted_id == uid else accepted_id


def _notify_help_closed(user_ids, user, rec):
    for uid in user_ids:
        _notify(
            uid,
            user,
            "Your help isn't needed now",
            f"{_name(user)} is sorted with '{rec['title']}'. Thanks for offering.",
            {"type": "offer_help_closed", "offer_id": rec["id"]},
        )


def mark_help_done(offer_id, user):
    """The accepted helper says the help is done ("Help Completed"). It stays
    in progress until the person who asked confirms (confirm_help_done), so
    nobody can close someone else's request or credit themselves."""
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    with _locked(OFFER_HELP_DIR):
        rec = _read_json(path)
        if not rec or _blocked(user, rec.get("creator_id")):
            return None, "Offer not found.", 404
        if rec.get("accepted_helper_id") != user.id:
            return None, "Only the accepted helper can mark this as done.", 403
        if rec.get("status") != "in_progress":
            return None, "This request isn't in progress.", 400
        first = not rec.get("helper_done_at")
        if first:
            rec["helper_done_at"] = rec["updated_at"] = timezone.now().isoformat()
            _write_json(path, rec)
    if first:
        _notify(
            rec["creator_id"],
            user,
            "Did you get the help?",
            f"{_name(user)} marked '{rec['title']}' as done. Confirm to resolve it.",
            {"type": "offer_help_done", "offer_id": offer_id},
        )
    return rec, None, 200


def confirm_help_done(offer_id, user, helped=True):
    """The person who asked answers the helper's "Help Completed": with
    [helped] the request is resolved and the helper credited; without, it
    stays in progress and the helper is told."""
    if not helped:
        path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
        with _locked(OFFER_HELP_DIR):
            rec = _read_json(path)
            err = _confirm_check(rec, user)
            if err:
                return (None, *err)
            rec.pop("helper_done_at", None)
            rec["updated_at"] = timezone.now().isoformat()
            _write_json(path, rec)
        _notify(
            rec["accepted_helper_id"],
            user,
            "Not done yet",
            f"{_name(user)} says '{rec['title']}' isn't sorted yet.",
            {"type": "offer_help_not_done", "offer_id": offer_id},
        )
        return rec, None, 200
    rec = get_help_offer(offer_id)
    err = _confirm_check(rec, user)
    if err:
        return (None, *err)
    return update_help_offer(
        offer_id, user,
        {"status": "completed", "helped_by": str(rec["accepted_helper_id"])},
    )


def _confirm_check(rec, user):
    if not rec:
        return "Offer not found.", 404
    if rec.get("creator_id") != user.id:
        return "Only the person who asked can confirm this.", 403
    if rec.get("status") != "in_progress" or not rec.get("helper_done_at"):
        return "The helper hasn't marked this as done.", 400
    return None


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
        # The area everyone sees ("Near Gandhi Park"); the address is private.
        "location": str(data.get("location") or "").strip()[:255],
        "address": _address(data),
        "address_shared_with": [],
        "address_requests": [],
        "audience": _audience(data),
        "reach_km": _reach_km(data.get("reach_km")),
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


def list_help_offers(
    user, *, filters=None, city=None, q=None, mine=False, board=False, position=None, circle=None,
):
    """``(offers, has_more)``, newest first. With [board], only what belongs on
    the app's board: open requests, plus the ones the user asked or is helping
    with, until closed. A board stops at BOARD_LIMIT, counted after [filters],
    so what someone looks for is found however old it is."""
    items = _without_blocked(_list_dir_records(OFFER_HELP_DIR), user, "creator_id")
    if board:
        items = [
            i for i in items
            if i.get("status") == "open"
            or (i.get("status") == "in_progress"
                and user.id in (i.get("creator_id"), i.get("accepted_helper_id")))
        ]
    if position is None and filters is not None:
        position = filters.position
    circle = circle or Circle(user)
    out = []
    for item in items:
        if mine and item.get("creator_id") != user.id:
            continue
        if not can_see_request(item, user, position, circle):
            continue
        if filters and not filters.allow_request(item, user, circle):
            continue
        if city and city.strip().lower() not in (item.get("city") or "").lower():
            continue
        if q:
            ql = q.strip().lower()
            if ql not in (item.get("title") or "").lower() and ql not in (item.get("description") or "").lower():
                continue
        out.append(item)
    return _page(out, limited=board)


def update_help_offer(offer_id, user, data, photos=()):
    """Edits a request, or moves it to another status. Only what is in [data]
    changes; see _edit_record for photos.

    Closing one as ``completed`` can say who helped: ``helped_by``, the id of
    someone who offered (it counts towards their completed helps), or empty
    for nobody on the list. Without it, whoever was accepted gets the credit.
    """
    new_status = str(data.get("status") or "").strip().lower()
    helped_by = str(data.get("helped_by") or "").strip()
    was = {}

    def check(rec):
        if not rec:
            return "Offer not found.", 404
        if rec.get("creator_id") != user.id:
            return "Only the creator can update this offer.", 403
        if rec.get("status") in ("completed", "cancelled") and "status" not in data:
            return "This request is already closed.", 400
        if "helped_by" in data and new_status != "completed":
            return "Say who helped when you close the request.", 400
        if helped_by and not _row_of(_standing(rec.get("responders") or []), helped_by):
            return "This person hasn't offered to help.", 400
        was["status"] = rec.get("status")
        return None

    def apply(rec):
        if "title" in data and str(data["title"]).strip():
            rec["title"] = str(data["title"]).strip()[:150]
        if "description" in data:
            rec["description"] = str(data["description"] or "").strip()[:2000]
        if "category" in data and str(data["category"]).strip().lower() in HELP_CATEGORIES:
            rec["category"] = str(data["category"]).strip().lower()
            rec["category_label"] = category_label(data, rec["category"])
        if "urgency" in data:
            urgency = str(data["urgency"] or "").strip().lower()
            if not urgency or urgency in HELP_URGENCIES:
                rec["urgency"] = urgency or None
        if "city" in data:
            rec["city"] = str(data["city"] or "").strip()[:100]
        if "location" in data:
            rec["location"] = str(data["location"] or "").strip()[:255]
        if "address" in data:
            address = _address(data)
            if address != rec.get("address"):
                # A new address isn't what anyone was given: ask again.
                rec["address_shared_with"] = []
                rec["address_requests"] = []
            rec["address"] = address
        if "audience" in data:
            rec["audience"] = _audience(data, rec.get("audience") or "everyone")
        if "reach_km" in data:
            rec["reach_km"] = _reach_km(data.get("reach_km"))
        if new_status in HELP_STATUSES and new_status != rec.get("status"):
            rec["status"] = new_status
            now_iso = timezone.now().isoformat()
            if new_status in ("completed", "cancelled"):
                rec["closed_at"] = now_iso
                if new_status == "completed":
                    rec["resolved_at"] = now_iso
            else:
                for key in ("closed_at", "resolved_at", "helper_done_at"):
                    rec.pop(key, None)
        if "helped_by" in data:
            row = _row_of(rec.get("responders") or [], helped_by) if helped_by else None
            rec["accepted_helper_id"] = row["user_id"] if row else None

    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    rec, err, code = _edit_record(path, data, photos, MAX_HELP_PHOTOS, check, apply)
    closed = ("completed", "cancelled")
    if not err and rec["status"] in closed and was["status"] not in closed:
        helper = rec.get("accepted_helper_id") if rec["status"] == "completed" else None
        if helper:
            _notify(
                helper,
                user,
                "Thanks for helping",
                f"{_name(user)} marked '{rec['title']}' as resolved with your help.",
                {"type": "offer_help_completed", "offer_id": offer_id},
            )
        _notify_help_closed(
            [r["user_id"] for r in _standing(rec.get("responders") or [])
             if r["user_id"] != helper],
            user, rec,
        )
    return rec, err, code


def delete_help_offer(offer_id, user):
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    with _locked(OFFER_HELP_DIR):
        rec = _read_json(path)
        if not rec:
            return False, "Offer not found.", 404
        if rec.get("creator_id") != user.id:
            return False, "Only the creator can delete this offer.", 403
        os.remove(path)
    _delete_photos(rec)
    return True, "Offer deleted.", 200


def respond_help_offer(offer_id, user, message="", position=None):
    """[user] offers to help. What they wrote waits on their row for the
    person who asked: no chat opens until they accept (decide_help_responder).
    """
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    # Who knows whom reads the database: settle it before taking the lock.
    rec = _read_json(path)
    if not rec or not can_see_request(rec, user, position):
        return None, "Offer not found.", 404
    with _locked(OFFER_HELP_DIR):
        rec = _read_json(path)
        if not rec or _blocked(user, rec.get("creator_id")):
            return None, "Offer not found.", 404
        if rec.get("creator_id") == user.id:
            return None, "Cannot respond to your own offer.", 400
        if rec.get("status") not in ("open", "in_progress"):
            return None, "This offer is no longer open.", 400
        responders = rec.setdefault("responders", [])
        row = _row_of(responders, user.id)
        if row is not None and row.get("status") == "declined":
            return None, "They've already found other help.", 400
        if row is None:
            now_iso = timezone.now().isoformat()
            new = {**_new_row(user, message, position), "responded_at": now_iso}
            new["chat_pending"] = bool(new["message"])
            responders.append(new)
            rec["updated_at"] = now_iso
            _write_json(path, rec)

    if row is None:
        _notify(
            rec["creator_id"],
            user,
            "Someone offered to help",
            f"{_name(user)} offered to help with '{rec['title']}'. Review and accept to chat.",
            {"type": "offer_help_response", "offer_id": offer_id},
        )
    return rec, None, 200


def withdraw_help_response(offer_id, user):
    """[user] can't help after all. A request they were accepted for opens
    again, and the person who asked is told."""
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    with _locked(OFFER_HELP_DIR):
        rec = _read_json(path)
        if not rec or _blocked(user, rec.get("creator_id")):
            return None, "Offer not found.", 404
        row = _row_of(_standing(rec.get("responders") or []), user.id)
        if row is None:
            return None, "You haven't offered to help.", 400
        if rec.get("status") not in ("open", "in_progress"):
            return None, "This request is already closed.", 400
        rec["responders"].remove(row)
        _forget_address(rec, user.id)
        was_accepted = rec.get("accepted_helper_id") == user.id
        if was_accepted:
            rec["accepted_helper_id"] = None
            rec["status"] = "open"
            rec.pop("helper_done_at", None)
        rec["updated_at"] = timezone.now().isoformat()
        _write_json(path, rec)
    if was_accepted:
        _notify(
            rec["creator_id"],
            user,
            "Your helper can't make it",
            f"{_name(user)} can't help with '{rec['title']}' any more. It's open again.",
            {"type": "offer_help_withdrawn", "offer_id": offer_id},
        )
    return rec, None, 200


def _forget_address(rec, user_id):
    for key in ("address_shared_with", "address_requests"):
        ids = rec.get(key) or []
        if user_id in ids:
            rec[key] = [i for i in ids if i != user_id]


ADDRESS_ACTIONS = ("request", "share", "revoke", "decline")


def help_address_access(offer_id, user, action, target_id=None):
    """The address on a request stays with the poster until they share it.

    Someone who offered to help asks for it (``request``). The poster
    ``share``s it with one of them (asked or not), ``decline``s an ask, or
    ``revoke``s it again. Returns ``(record, error, status)``.
    """
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    if action not in ADDRESS_ACTIONS:
        return None, f"action must be one of: {', '.join(ADDRESS_ACTIONS)}.", 400
    with _locked(OFFER_HELP_DIR):
        rec = _read_json(path)
        if not rec or _blocked(user, rec.get("creator_id")):
            return None, "Offer not found.", 404
        if rec.get("status") not in ("open", "in_progress"):
            return None, "This request is already closed.", 400
        if not rec.get("address"):
            return None, "There's no address on this request.", 400
        shared = rec.setdefault("address_shared_with", [])
        asks = rec.setdefault("address_requests", [])
        owner = rec.get("creator_id") == user.id

        if action == "request":
            if owner:
                return None, "It's your own address.", 400
            if not _involved(rec, user.id):
                return None, "Offer to help first, then ask for the address.", 400
            asked = user.id not in shared and user.id not in asks
            if asked:
                asks.append(user.id)
            notify_id = rec["creator_id"] if asked else None
        else:
            if not owner:
                return None, "Only the person who asked can do this.", 403
            row = _row_of(_standing(rec.get("responders") or []), target_id)
            if row is None:
                return None, "This person hasn't offered to help.", 404
            uid = row["user_id"]
            notify_id = None
            if action == "share":
                if uid not in shared:
                    shared.append(uid)
                    notify_id = uid
                _forget_from(asks, uid)
            else:
                _forget_address(rec, uid)
        rec["updated_at"] = timezone.now().isoformat()
        _write_json(path, rec)

    if notify_id and action == "request":
        _notify(
            notify_id, user,
            "Someone asked for your address",
            f"{_name(user)} asked for the address on '{rec['title']}'. Only you can share it.",
            {"type": "offer_help_address_request", "offer_id": offer_id},
        )
    elif notify_id:
        _notify(
            notify_id, user,
            "Address shared with you",
            f"{_name(user)} shared the address for '{rec['title']}'.",
            {"type": "offer_help_address_shared", "offer_id": offer_id},
        )
    return rec, None, 200


def _forget_from(ids, user_id):
    while user_id in ids:
        ids.remove(user_id)


# ---------------------------------------------------------------------------
# Giveaway
# ---------------------------------------------------------------------------

def _askers(rec):
    """Who asked for the item [rec], a row each. Ones from before requests
    were kept are known by id alone."""
    rows = rec.get("requests") or []
    known = {r.get("user_id") for r in rows}
    return rows + [
        {"user_id": uid} for uid in rec.get("participants") or [] if uid not in known
    ]


def can_see_giveaway(rec, user, position=None, circle=None):
    """Whether [user] may see giveaway [rec]; see can_see_request. The host
    and anyone who asked and wasn't turned down always can."""
    if rec.get("host_id") == user.id:
        return True
    row = _row_of(_askers(rec), user.id)
    if row is not None and row.get("status") != "declined":
        return True
    return _within(rec, rec.get("host_id"), user, position, circle)


def present_giveaway(rec, viewer):
    """[rec] as [viewer] may see it."""
    me = viewer.user.id
    mine = rec.get("host_id") == me
    entered = rec.get("participants") or []
    who = viewer.person(rec.get("host_id"), rec.get("host_name", ""))
    private = {"position", "photos", "requests", "accepted_user_id", "given_to"}
    out = {k: v for k, v in rec.items() if k not in private}
    out.update(
        kind=rec.get("kind") or "raffle",
        audience=rec.get("audience") or "everyone",
        reach_km=rec.get("reach_km"),
        owner_circle=viewer.circle.relation(rec.get("host_id")),
        host_name=who["name"],
        host_avatar_url=who["avatar_url"],
        photo_urls=viewer.photos(rec),
        distance_km=viewer.distance_to(rec),
        is_mine=mine,
        entry_count=len(entered),
        has_entered=me in entered,
    )
    if rec.get("kind") == "item":
        rows = _askers(rec)
        my_request = _answer_state(_row_of(rows, me), rec.get("accepted_user_id"))
        out.update(
            # Who asked for an item is between each of them and its owner.
            participants=[uid for uid in entered if mine or uid == me],
            my_request=my_request,
            is_reserved=bool(rec.get("accepted_user_id")),
            request_count=len(_standing(rows)) if mine else 0,
            host_exi_id=(
                viewer.exi_id(rec.get("host_id"))
                if my_request in ("pending", "accepted") else ""
            ),
        )
    return out


def giveaway_requesters(rec, viewer):
    """The people who asked for the item [rec], for its "Requests" sheet."""
    if rec.get("kind") != "item":
        return []
    return _answer_cards(
        rec, _askers(rec), rec.get("accepted_user_id"), viewer,
        owner=rec.get("host_id") == viewer.user.id,
    )


def _notify_item_gone(user_ids, user, rec):
    for uid in user_ids:
        _notify(
            uid,
            user,
            "This item went to someone else",
            f"{_name(user)} is giving '{rec['title']}' to someone else.",
            {"type": "giveaway_closed", "giveaway_id": rec["id"]},
        )


def decide_giveaway_requester(giveaway_id, user, requester_id, action):
    """The owner promises an item to someone who asked (``accept``), or turns
    them down (``decline``). It stays on the board, reserved, until given."""
    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    with _locked(GIVEAWAYS_DIR):
        rec = _read_json(path)
        if not rec or rec.get("kind") != "item":
            return None, "Giveaway not found.", 404
        if rec.get("host_id") != user.id:
            return None, "Only the host can do this.", 403
        if action not in ("accept", "decline"):
            return None, "action must be 'accept' or 'decline'.", 400
        if rec.get("status") != "active":
            return None, "This item has already been given away.", 400
        rows = rec["requests"] = _askers(rec)
        row = _row_of(rows, requester_id)
        if row is None:
            return None, "This person hasn't asked for it.", 404
        before = rec.get("accepted_user_id")
        after = rec["accepted_user_id"] = _decide(rows, row, before, action)
        _write_json(path, rec)

    if after != before:
        if after:
            _notify(
                after,
                user,
                "It's yours",
                f"{_name(user)} is keeping '{rec['title']}' for you.",
                {"type": "giveaway_accepted", "giveaway_id": giveaway_id},
            )
        if before:
            _notify_item_gone([before], user, rec)
    return rec, None, 200


def update_giveaway(giveaway_id, user, data, photos=()):
    """Edits an item, or marks it as given away or available again. Only what
    is in [data] changes; see _edit_record for photos.

    Marking it ``given`` can say to whom: ``given_to``, the id of someone who
    asked, or empty for anyone else. Without it, whoever it was promised to.
    """
    photos = list(photos)
    new_status = str(data.get("status") or "").strip().lower()
    given_to = str(data.get("given_to") or "").strip()
    was = {}

    def check(rec):
        if not rec:
            return "Giveaway not found.", 404
        if rec.get("host_id") != user.id:
            return "Only the host can update this giveaway.", 403
        if rec.get("kind") != "item":
            return "Only items can be changed.", 400
        if "status" in data:
            if new_status not in ITEM_STATUSES:
                return "status must be 'active' or 'given'.", 400
        elif rec.get("status") != "active":
            return "This item has already been given away.", 400
        if "given_to" in data and new_status != "given":
            return "Say who has it when you mark it as given.", 400
        if given_to and not _row_of(_standing(_askers(rec)), given_to):
            return "This person hasn't asked for it.", 400
        if "title" in data and not str(data["title"] or "").strip():
            return "Title is required.", 400
        if "keep_photos" in data and not photos:
            names = str(data.get("keep_photos") or "").split(",")
            own = {os.path.basename(p) for p in rec.get("photos") or []}
            if not own & {n.strip() for n in names}:
                return "Add a photo of the item.", 400
        was["status"] = rec.get("status")
        return None

    def apply(rec):
        if "title" in data:
            title = str(data["title"]).strip()[:150]
            # An item is its own prize unless it was given another name.
            if rec.get("prize") == rec.get("title"):
                rec["prize"] = title
            rec["title"] = title
        if "description" in data:
            rec["description"] = str(data["description"] or "").strip()[:2000]
        if "category" in data and str(data["category"]).strip().lower() in ITEM_CATEGORIES:
            rec["category"] = str(data["category"]).strip().lower()
            rec["category_label"] = category_label(data, rec["category"])
        if "condition" in data:
            rec["condition"] = str(data["condition"] or "").strip()[:40]
        if "location" in data:
            rec["location"] = str(data["location"] or "").strip()[:255]
        if "audience" in data:
            rec["audience"] = _audience(data, rec.get("audience") or "everyone")
        if "reach_km" in data:
            rec["reach_km"] = _reach_km(data.get("reach_km"))
        if not new_status:
            return
        if new_status == "active" and rec.get("status") == "given":
            # Back on the board: it is nobody's again.
            rec["accepted_user_id"] = rec["given_to"] = None
        elif new_status == "given" and rec.get("status") != "given":
            if "given_to" in data:
                row = _row_of(_askers(rec), given_to) if given_to else None
                rec["accepted_user_id"] = row["user_id"] if row else None
            rec["given_to"] = rec.get("accepted_user_id")
        rec["status"] = new_status

    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    rec, err, code = _edit_record(path, data, photos, MAX_ITEM_PHOTOS, check, apply)
    if not err and rec["status"] == "given" and was["status"] != "given":
        receiver = rec.get("given_to")
        if receiver:
            _notify(
                receiver,
                user,
                "Enjoy your item",
                f"{_name(user)} marked '{rec['title']}' as given to you.",
                {"type": "giveaway_given", "giveaway_id": giveaway_id},
            )
        _notify_item_gone(
            [r["user_id"] for r in _standing(_askers(rec)) if r["user_id"] != receiver],
            user, rec,
        )
    return rec, err, code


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
    paths, err = save_photos(photos, MAX_ITEM_PHOTOS if kind == "item" else 1)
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
        "audience": _audience(data),
        "reach_km": _reach_km(data.get("reach_km")),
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


def list_giveaways(
    user, *, filters=None, mine=False, chat_id=None, kind=None, position=None, circle=None,
):
    """``(giveaways, has_more)``, newest first; see list_help_offers."""
    kind = (kind or "").strip().lower()
    items = _without_blocked(_list_dir_records(GIVEAWAYS_DIR), user, "host_id")
    if kind:
        items = [i for i in items if (i.get("kind") or "raffle") == kind]
    if position is None and filters is not None:
        position = filters.position
    circle = circle or Circle(user)
    out = []
    for item in items:
        if mine and item.get("host_id") != user.id:
            continue
        if not can_see_giveaway(item, user, position, circle):
            continue
        if filters and not filters.allow_giveaway(item, user, circle):
            continue
        if chat_id and item.get("conversation_id") != str(chat_id):
            continue
        out.append(item)
    return _page(out, limited=kind == "item")


def delete_giveaway(giveaway_id, user):
    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    with _locked(GIVEAWAYS_DIR):
        rec = _read_json(path)
        if not rec:
            return False, "Giveaway not found.", 404
        if rec.get("host_id") != user.id:
            return False, "Only the host can delete this giveaway.", 403
        os.remove(path)
    _delete_photos(rec)
    return True, "Giveaway deleted.", 200


def withdraw_giveaway_request(giveaway_id, user):
    """[user] doesn't need the item after all. If it was promised to them it
    is free again, and the owner is told."""
    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    with _locked(GIVEAWAYS_DIR):
        rec = _read_json(path)
        if not rec or rec.get("kind") != "item" or _blocked(user, rec.get("host_id")):
            return None, "Giveaway not found.", 404
        if _row_of(_standing(_askers(rec)), user.id) is None:
            return None, "You haven't asked for this.", 400
        if rec.get("status") != "active":
            return None, "This item has already been given away.", 400
        rec["requests"] = [r for r in rec.get("requests") or [] if r["user_id"] != user.id]
        rec["participants"] = [uid for uid in rec["participants"] if uid != user.id]
        was_accepted = rec.get("accepted_user_id") == user.id
        if was_accepted:
            rec["accepted_user_id"] = None
        _write_json(path, rec)
    if was_accepted:
        _notify(
            rec["host_id"],
            user,
            "Your item is free again",
            f"{_name(user)} doesn't need '{rec['title']}' any more.",
            {"type": "giveaway_withdrawn", "giveaway_id": giveaway_id},
        )
    return rec, None, 200


def giveaway_to_ask_about(giveaway_id, user, position=None):
    """The item [user] wants to ask its owner about, while it is there."""
    rec = get_giveaway(giveaway_id)
    if (
        not rec or rec.get("kind") != "item" or _blocked(user, rec.get("host_id"))
        or not can_see_giveaway(rec, user, position)
    ):
        return None, "Giveaway not found.", 404
    if rec.get("host_id") == user.id:
        return None, "This is your own item.", 400
    if rec.get("status") != "active":
        return None, "This item has already been given away.", 400
    return rec, None, 200


def enter_giveaway(giveaway_id, user, message="", position=None, deliver=None):
    """Enters a raffle, or asks for an item; see respond_help_offer for
    [deliver]."""
    # Who knows whom reads the database: settle it before taking the lock.
    rec = get_giveaway(giveaway_id)
    if rec and not can_see_giveaway(rec, user, position):
        return None, "Giveaway not found.", 404
    with _locked(GIVEAWAYS_DIR):
        rec, err, code, is_new = _enter(giveaway_id, user, message, position)
    if err or rec.get("kind") != "item":
        return rec, err, code
    delivered = deliver(rec) if deliver else False
    if is_new:
        _notify(
            rec["host_id"],
            user,
            "Someone needs your item",
            f"{_name(user)} asked for '{rec['title']}'.",
            {"type": "giveaway_request", "giveaway_id": giveaway_id},
            push=not delivered,
        )
    return rec, None, 200


def _enter(giveaway_id, user, message, position):
    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    rec = _read_json(path)
    if not rec or _blocked(user, rec.get("host_id")):
        return None, "Giveaway not found.", 404, False
    if rec.get("status") != "active":
        return None, "This giveaway is no longer active.", 400, False
    if rec.get("host_id") == user.id:
        return None, "Host cannot enter their own giveaway.", 400, False

    ends_at = rec.get("ends_at")
    if ends_at:
        try:
            dt = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt)
            if dt <= timezone.now():
                return None, "This giveaway has already ended.", 400, False
        except Exception:
            pass

    participants = rec.setdefault("participants", [])
    if user.id in participants:
        row = _row_of(_askers(rec), user.id)
        if row.get("status") == "declined":
            return None, "This item is going to someone else.", 400, False
        return rec, None, 200, False
    participants.append(user.id)
    if rec.get("kind") == "item":
        rec.setdefault("requests", []).append({
            **_new_row(user, message, position),
            "responded_at": timezone.now().isoformat(),
        })
    _write_json(path, rec)
    return rec, None, 200, True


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
