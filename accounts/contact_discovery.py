"""
Address-book discovery: "which of my phone contacts are on exi?"

POST /api/contacts/sync/

    {"contacts": [{"phone": "+91 98765 43210", "name": "Rahul"}, ...]}
    (or {"phones": ["+919876543210", ...]})

Answers only with the numbers that belong to someone on exi who lets this
person find them by phone:

    {
      "checked": 412,
      "count": 9,
      "matches": [
        {"phone": "+91 98765 43210",       # exactly as sent, so the client
         "user": {...PublicProfile...},     # can map it back to its contact
         "conversation_id": "uuid" | null,
         "is_contact": true}
      ]
    }

Design notes:

* Nothing uploaded is stored. Matching is done in one query per chunk by the
  last 10 digits, the same rule ``_find_user_by_phone`` uses, so "+91 98765
  43210", "098765 43210" and "9876543210" all meet the same account.
* Privacy is the owner's ``find_by_phone`` setting: ``nobody`` is never
  returned; ``contacts`` only when the owner has the requester's number saved
  or they already share a direct chat (the owner's address book decides, not
  the requester's, or uploading a number would be enough to pass).
* Blocks in either direction hide the match.
* A request is capped, and a per-user throttle stops the endpoint being used
  to walk the phone-number space.
"""

import re

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.db.models.functions import Right
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from .models import BlockedUser
from .serializers import PublicProfileSerializer
from .user_preferences import get_section_preferences

User = get_user_model()

MAX_NUMBERS_PER_REQUEST = 3000
_QUERY_CHUNK = 500
_MIN_DIGITS = 10


def phone_key(raw):
    """The matching key for a phone number: its last 10 digits, or None."""
    if not raw:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if len(digits) < _MIN_DIGITS:
        return None
    return digits[-_MIN_DIGITS:]


class ContactSyncThrottle(UserRateThrottle):
    """Generous for a phone re-syncing its address book; useless for a
    scraper. Not tied to settings so it works without a rates entry."""

    scope = "contact_sync"
    rate = "20/hour"

    def get_rate(self):
        return self.rate


def _owner_saved_requester(owner, requester_key):
    if not requester_key:
        return False
    prefs = get_section_preferences(owner.id, "contacts") or {}
    for c in prefs.get("contact_list", []) or []:
        if isinstance(c, dict) and phone_key(c.get("phone_number")) == requester_key:
            return True
    return False


def allows_phone_discovery(target, requester, direct_chat_ids=None):
    """Whether ``requester`` may learn that ``target`` holds their number."""
    if target.id == requester.id:
        return False
    prefs = get_section_preferences(target.id, "privacy") or {}
    rule = str(prefs.get("find_by_phone", "everyone")).lower()
    if rule in ("nobody", "no_one", "none"):
        return False
    if rule in ("contacts", "my_contacts"):
        if direct_chat_ids is not None and target.id in direct_chat_ids:
            return True
        return _owner_saved_requester(target, phone_key(requester.phone))
    return True


def _direct_chat_partner_ids(user):
    """Ids of everyone ``user`` shares a direct conversation with, and the
    conversation id for each."""
    from chats.models import ConversationParticipant

    mine = ConversationParticipant.objects.filter(
        user=user, conversation__type="direct"
    ).values_list("conversation_id", flat=True)
    rows = (
        ConversationParticipant.objects.filter(conversation_id__in=list(mine))
        .exclude(user=user)
        .values_list("user_id", "conversation_id")
    )
    return {uid: cid for uid, cid in rows}


def _incoming_numbers(data):
    """The raw numbers in the request body, in order, without duplicates."""
    raw = []
    contacts = data.get("contacts")
    if isinstance(contacts, list):
        for c in contacts:
            if isinstance(c, dict):
                for key in ("phone", "phone_number", "number", "e164"):
                    if c.get(key):
                        raw.append(str(c[key]))
                        break
                for p in c.get("phones", []) or []:
                    raw.append(str(p))
            elif isinstance(c, str):
                raw.append(c)
    phones = data.get("phones")
    if isinstance(phones, list):
        raw.extend(str(p) for p in phones if p)
    seen = set()
    out = []
    for p in raw:
        p = p.strip()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


class ContactSyncView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [ContactSyncThrottle]

    def post(self, request):
        numbers = _incoming_numbers(request.data if isinstance(request.data, dict) else {})
        if not numbers:
            return Response(
                {"detail": "Send 'contacts' or 'phones'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(numbers) > MAX_NUMBERS_PER_REQUEST:
            return Response(
                {
                    "detail": f"At most {MAX_NUMBERS_PER_REQUEST} numbers per request.",
                    "max": MAX_NUMBERS_PER_REQUEST,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        me = request.user
        my_key = phone_key(me.phone)

        # key -> the raw strings sent for it (one person may be saved twice).
        by_key = {}
        for raw in numbers:
            key = phone_key(raw)
            if key and key != my_key:
                by_key.setdefault(key, []).append(raw)

        keys = list(by_key)
        found = {}
        for i in range(0, len(keys), _QUERY_CHUNK):
            chunk = keys[i : i + _QUERY_CHUNK]
            qs = (
                User.objects.filter(is_active=True, phone__isnull=False)
                .exclude(phone="")
                .exclude(id=me.id)
                .annotate(tail=Right("phone", _MIN_DIGITS))
                .filter(tail__in=chunk)
            )
            for u in qs:
                found.setdefault(u.tail, u)

        from accounts.views import _upsert_user_contact, _resolve_matched_user_for_contact
        from chats.chat_permissions import refresh_direct_chat_connection_state

        sync_removals = bool(request.data.get("sync_removals", False)) if isinstance(request.data, dict) else False
        if sync_removals:
            prefs = get_section_preferences(me.id, "contacts") or {}
            existing_list = list(prefs.get("contact_list", []) or [])
            kept = []
            removed_users = []
            for item in existing_list:
                if not isinstance(item, dict):
                    continue
                item_key = phone_key(item.get("phone_number") or "")
                if item.get("addition_method") == "phone" and item_key and item_key not in by_key:
                    u = _resolve_matched_user_for_contact(item)
                    if u:
                        removed_users.append(u)
                    continue
                kept.append(item)
            if len(kept) != len(existing_list):
                from accounts.user_preferences import update_section_preferences
                update_section_preferences(me.id, "contacts", {"contact_list": kept})
                for u in removed_users:
                    refresh_direct_chat_connection_state(me, u)

        if not found:
            return Response({"checked": len(numbers), "count": 0, "matches": []})

        ids = [u.id for u in found.values()]
        blocked = set()
        for a, b in BlockedUser.objects.filter(
            Q(blocker=me, blocked_id__in=ids) | Q(blocked=me, blocker_id__in=ids)
        ).values_list("blocker_id", "blocked_id"):
            blocked.add(b if a == me.id else a)

        partners = _direct_chat_partner_ids(me)

        save_matches = bool(request.data.get("save_matches", False)) if isinstance(request.data, dict) else False
        save_matches = bool(request.data.get("save_matches", True)) if isinstance(request.data, dict) else True
        saved_count = 0

        matches = []
        for key, user in found.items():
            if user.id in blocked:
                continue
            if not allows_phone_discovery(user, me, direct_chat_ids=partners):
                continue
            profile = PublicProfileSerializer(user, context={"request": request}).data
            conv = partners.get(user.id)
            already_saved = _owner_saved_requester(me, key)
            if save_matches and not already_saved:
                from accounts.views import _upsert_user_contact

            if save_matches:
                _upsert_user_contact(
                    me,
                    first_name=(user.display_name or user.full_name or user.username or "Contact"),
                    last_name="",
                    phone_number=by_key[key][0],
                    matched_user=user,
                    addition_method="phone",
                    raw_permissions=None,
                )
                refresh_direct_chat_connection_state(me, user)
                if not already_saved:
                    saved_count += 1
                already_saved = True
                saved_count += 1
            for raw in by_key[key]:
                matches.append(
                    {
                        "phone": raw,
                        "user": profile,
                        "conversation_id": str(conv) if conv else None,
                        "is_contact": conv is not None or already_saved,
                        "addition_method": "phone",
                        "show_exi_restrictions": False,
                    }
                )

        return Response(
            {
                "checked": len(numbers),
                "count": len(matches),
                "saved_count": saved_count,
                "matches": matches,
            }
        )
