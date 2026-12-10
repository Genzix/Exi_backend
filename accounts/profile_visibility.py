"""
Profile & EXI Card visibility: what other people see of you.

    GET   /api/profile/visibility/
    PATCH /api/profile/visibility/   {"location": "contacts", "show_phone": true}

One place for every "who can see this?" choice about your profile, so the
app's Profile & EXI Card screen reads and saves them together:

- profile_photo, about, profession, location: "everyone" | "contacts" | "nobody"
- show_exi_id_on_profile: whether your exi ID shows on your profile
- show_phone, show_email: whether your number / email show on your EXI card

The choices are stored where the rest of the server already reads them (the
"privacy" and "exi_card" preference sections, and UserPrivacySettings for
the photo), so the public profile, the EXI card and chat lists all apply
them through `accounts.utils.visible_profile_fields`.

A PATCH is all-or-nothing: an unknown key or a value out of range is a 400
naming the field, and nothing is saved.
"""

from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.user_preferences import get_section_preferences, update_section_preferences
from accounts.utils import get_or_create_privacy_settings, privacy_settings_or_default

AUDIENCES = ("everyone", "contacts", "nobody")
AUDIENCE_LABELS = {
    "everyone": "Everyone",
    "contacts": "My Contacts",
    "nobody": "Nobody",
}

# Field -> where it lives. Audience fields are in the "privacy" section,
# switches in "privacy" or "exi_card".
AUDIENCE_FIELDS = ("profile_photo", "about", "profession", "location")
PRIVACY_SWITCHES = ("show_exi_id_on_profile",)
CARD_SWITCHES = ("show_phone", "show_email")

DEFAULTS = {
    "profile_photo": "everyone",
    "about": "everyone",
    "profession": "everyone",
    "location": "everyone",
    "show_exi_id_on_profile": True,
    "show_phone": False,
    "show_email": False,
}

_AUDIENCE_ALIASES = {
    "everyone": "everyone",
    "anyone": "everyone",
    "all": "everyone",
    "contacts": "contacts",
    "my_contacts": "contacts",
    # The server also knows "my contacts except…"; this screen offers the
    # plain three, and reads an exception list as "contacts" for display.
    "contacts_except": "contacts",
    "my_contacts_except": "contacts",
    "nobody": "nobody",
    "none": "nobody",
    "no_one": "nobody",
}


def _audience(raw):
    """A stored or sent audience as one of AUDIENCES; None if it isn't one."""
    if isinstance(raw, dict):
        raw = raw.get("value")
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower().replace(" ", "_").replace("-", "_")
    return _AUDIENCE_ALIASES.get(key)


def _switch(raw):
    """A sent switch as a bool; None if it isn't one."""
    if isinstance(raw, dict):
        raw = raw.get("value")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        v = raw.strip().lower()
        if v in ("true", "on", "1", "yes"):
            return True
        if v in ("false", "off", "0", "no"):
            return False
    return None


def get_profile_visibility(user):
    privacy = get_section_preferences(user.id, "privacy") or {}
    card = get_section_preferences(user.id, "exi_card") or {}
    db = privacy_settings_or_default(user)

    settings = {}
    for field in AUDIENCE_FIELDS:
        stored = privacy.get(field)
        if stored is None and field == "profile_photo":
            stored = "everyone" if db.show_profile_photo else "nobody"
        settings[field] = _audience(stored) or DEFAULTS[field]
    for field in PRIVACY_SWITCHES:
        value = _switch(privacy.get(field))
        settings[field] = DEFAULTS[field] if value is None else value
    for field in CARD_SWITCHES:
        value = _switch(card.get(field))
        settings[field] = DEFAULTS[field] if value is None else value

    return {
        "settings": settings,
        "options": list(AUDIENCES),
        "labels": AUDIENCE_LABELS,
    }


def update_profile_visibility(user, data):
    """Validates every key first, then saves. Returns (body, errors)."""
    if not isinstance(data, dict):
        return None, {"detail": "Send a JSON object."}

    privacy_changes, card_changes, errors = {}, {}, {}
    for key, raw in data.items():
        if key in AUDIENCE_FIELDS:
            value = _audience(raw)
            if value is None:
                errors[key] = f"Must be one of: {', '.join(AUDIENCES)}."
            else:
                privacy_changes[key] = value
        elif key in PRIVACY_SWITCHES or key in CARD_SWITCHES:
            value = _switch(raw)
            if value is None:
                errors[key] = "Must be true or false."
            elif key in PRIVACY_SWITCHES:
                privacy_changes[key] = value
            else:
                card_changes[key] = value
        else:
            errors[key] = "Unknown setting."
    if errors:
        return None, errors

    if privacy_changes:
        # A plain choice replaces any older "except" list for that field
        # (saving merges keys, so the list is emptied, not left out).
        for field in AUDIENCE_FIELDS:
            if field in privacy_changes:
                privacy_changes[f"{field}_except"] = []
        if "about" in privacy_changes:
            privacy_changes["about_excluded_contacts"] = []
        update_section_preferences(user.id, "privacy", privacy_changes)
        if "profile_photo" in privacy_changes:
            db = get_or_create_privacy_settings(user)
            db.show_profile_photo = privacy_changes["profile_photo"] != "nobody"
            db.save(update_fields=["show_profile_photo", "updated_at"])
    if card_changes:
        update_section_preferences(user.id, "exi_card", card_changes)

    if privacy_changes or card_changes:
        # Whoever has your card open sees the change now, not after a restart.
        from chats.utils import broadcast_profile_updated

        broadcast_profile_updated(user)

    return get_profile_visibility(user), None


class ProfileVisibilityView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(get_profile_visibility(request.user))

    def patch(self, request):
        body, errors = update_profile_visibility(request.user, request.data)
        if errors:
            detail = next(iter(errors.values())) if len(errors) == 1 else "Some settings are not valid."
            return Response({"detail": detail, "errors": errors}, status=status.HTTP_400_BAD_REQUEST)
        return Response(body)

    put = patch
