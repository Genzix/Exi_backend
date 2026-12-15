import json
import os
import secrets
import uuid
from datetime import datetime

from django.conf import settings
from django.utils import timezone

OFFER_HELP_DIR = os.path.join(settings.BASE_DIR, "data", "offer_help")
GIVEAWAYS_DIR = os.path.join(settings.BASE_DIR, "data", "giveaways")
os.makedirs(OFFER_HELP_DIR, exist_ok=True)
os.makedirs(GIVEAWAYS_DIR, exist_ok=True)

HELP_CATEGORIES = ("errands", "tech", "tutoring", "medical", "transport", "other")
HELP_STATUSES = ("open", "in_progress", "completed", "cancelled")
GIVEAWAY_ELIGIBILITY = ("everyone", "contacts", "group")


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
# Offer Help
# ---------------------------------------------------------------------------

def create_help_offer(user, data):
    title = (data.get("title") or "").strip()
    if not title:
        return None, "Title is required."

    category = str(data.get("category") or "other").strip().lower()
    if category not in HELP_CATEGORIES:
        category = "other"

    now_iso = timezone.now().isoformat()
    offer_id = str(uuid.uuid4())
    record = {
        "id": offer_id,
        "creator_id": user.id,
        "creator_name": user.display_name or user.full_name or user.username,
        "title": title[:150],
        "description": str(data.get("description") or "").strip()[:2000],
        "category": category,
        "city": str(data.get("city") or "").strip()[:100],
        "location": str(data.get("location") or "").strip()[:255],
        "status": "open",
        "responders": [],
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    _write_json(os.path.join(OFFER_HELP_DIR, f"{offer_id}.json"), record)
    return record, None


def get_help_offer(offer_id):
    return _read_json(os.path.join(OFFER_HELP_DIR, f"{offer_id}.json"))


def list_help_offers(user, *, category=None, city=None, q=None, mine=False):
    items = _list_dir_records(OFFER_HELP_DIR)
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
    return out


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
    return True, "Offer deleted.", 200


def respond_help_offer(offer_id, user, message=""):
    path = os.path.join(OFFER_HELP_DIR, f"{offer_id}.json")
    rec = _read_json(path)
    if not rec:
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
            "responded_at": timezone.now().isoformat(),
        })
        rec["updated_at"] = timezone.now().isoformat()
        _write_json(path, rec)

        try:
            from django.contrib.auth import get_user_model
            from chats.utils import create_notification

            creator = get_user_model().objects.filter(id=rec["creator_id"]).first()
            if creator:
                create_notification(
                    recipient=creator,
                    sender=user,
                    notification_type="system",
                    title="New response to your help offer",
                    body=f"{user.display_name or user.username} responded to '{rec['title']}'.",
                    data={"type": "offer_help_response", "offer_id": offer_id},
                )
        except Exception:
            pass

    return rec, None, 200


# ---------------------------------------------------------------------------
# Giveaway
# ---------------------------------------------------------------------------

def create_giveaway(user, data):
    title = (data.get("title") or "").strip()
    prize = (data.get("prize") or "").strip()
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


def list_giveaways(user, *, status_filter=None, mine=False, chat_id=None):
    items = _list_dir_records(GIVEAWAYS_DIR)
    out = []
    for item in items:
        if mine and item.get("host_id") != user.id:
            continue
        if status_filter and item.get("status") != status_filter.strip().lower():
            continue
        if chat_id and item.get("conversation_id") != str(chat_id):
            continue
        out.append(item)
    return out


def delete_giveaway(giveaway_id, user):
    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    rec = _read_json(path)
    if not rec:
        return False, "Giveaway not found.", 404
    if rec.get("host_id") != user.id:
        return False, "Only the host can delete this giveaway.", 403
    os.remove(path)
    return True, "Giveaway deleted.", 200


def enter_giveaway(giveaway_id, user):
    path = os.path.join(GIVEAWAYS_DIR, f"{giveaway_id}.json")
    rec = _read_json(path)
    if not rec:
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
