"""Moves EXI Help requests saved between 22 and 23 Dec 2026 into the board.

For two days a second copy of the Offer Help views wrote requests to
data/user_preferences/exi_help_requests.json instead of data/offer_help/,
where the app looks. This turns each one into an ordinary request. Run once
after deploying; running it again changes nothing.

    python manage.py import_help_requests [--dry-run]
"""
import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from accounts import community
from accounts.user_preferences import PREFS_DIR

SOURCE = os.path.join(PREFS_DIR, "exi_help_requests.json")
STATUSES = {
    "OPEN": "open", "IN_PROGRESS": "in_progress", "AWAITING_CONFIRMATION": "in_progress",
    "RESOLVED": "completed", "CLOSED": "completed",
    "CANCELLED": "cancelled", "EXPIRED": "cancelled",
}


def convert(old, names):
    owner = old.get("owner_id")
    status = STATUSES.get(str(old.get("status") or "OPEN").upper(), "open")
    helper = old.get("accepted_helper_id")
    position = None
    if old.get("latitude") is not None and old.get("longitude") is not None:
        position = community.parse_position(
            {"lat": old["latitude"], "lng": old["longitude"]}
        )
    responders = []
    for r in old.get("responders") or []:
        if r.get("user_id") is None:
            continue
        responders.append({
            "user_id": r["user_id"],
            "name": names.get(r["user_id"], ""),
            "message": str(r.get("message") or "")[:community.MAX_ANSWER_MESSAGE],
            "position": None,
            "responded_at": r.get("created_at"),
            **({"status": "declined"} if r.get("status") == "rejected" else {}),
            **({"status": "accepted"} if r.get("user_id") == helper else {}),
        })
    urgency = {"urgent": "now", "high": "now"}.get(str(old.get("priority") or "").lower())
    category = str(old.get("category") or "other").lower()
    rec = {
        "id": old["id"],
        "creator_id": owner,
        "creator_name": old.get("display_name") or names.get(owner, ""),
        "title": str(old.get("title") or "")[:150],
        "description": str(old.get("description") or "")[:2000],
        "category": category if category in community.HELP_CATEGORIES else "other",
        "category_label": "",
        "city": "",
        "location": str(old.get("approximate_area") or "")[:255],
        "address": community._address({"address": old.get("exact_address")}),
        "address_shared_with": list(old.get("approved_address_user_ids") or []),
        "address_requests": list(old.get("pending_address_user_ids") or []),
        "audience": old.get("audience") if old.get("audience") in community.HELP_AUDIENCES else "everyone",
        "reach_km": community._reach_km(old.get("radius_km")),
        "position": position,
        "urgency": urgency,
        # Never uploaded: those views took no files.
        "photos": [],
        "status": status,
        "accepted_helper_id": helper if status in ("in_progress", "completed") else None,
        "responders": responders,
        "created_at": old.get("created_at"),
        "updated_at": old.get("updated_at") or old.get("created_at"),
    }
    if str(old.get("status") or "").upper() == "AWAITING_CONFIRMATION":
        rec["helper_done_at"] = rec["updated_at"]
    if status in ("completed", "cancelled"):
        rec["closed_at"] = rec["updated_at"]
        if status == "completed":
            rec["resolved_at"] = rec["updated_at"]
    return rec


class Command(BaseCommand):
    help = "Move EXI Help requests from exi_help_requests.json into data/offer_help/."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, dry_run=False, **options):
        old = community._read_json(SOURCE)
        if not isinstance(old, list) or not old:
            self.stdout.write("Nothing to import.")
            return
        ids = set()
        for o in old:
            ids.add(o.get("owner_id"))
            ids.update(r.get("user_id") for r in o.get("responders") or [])
        names = {
            u.id: community._name(u)
            for u in get_user_model().objects.filter(id__in=ids - {None})
        }
        moved = skipped = 0
        with community._locked(community.OFFER_HELP_DIR):
            for o in old:
                if not o.get("id") or o.get("owner_id") is None:
                    skipped += 1
                    continue
                path = os.path.join(community.OFFER_HELP_DIR, f"{o['id']}.json")
                if os.path.exists(path):
                    skipped += 1
                    continue
                if not dry_run:
                    community._write_json(path, convert(o, names))
                moved += 1
        if not dry_run and moved:
            os.replace(SOURCE, f"{SOURCE}.imported")
        self.stdout.write(
            f"{'Would move' if dry_run else 'Moved'} {moved} request(s); skipped {skipped}."
        )
