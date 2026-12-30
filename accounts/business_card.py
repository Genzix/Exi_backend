"""
What a business shows on its public card, and the rules that enforce it.

A business owner chooses which of their details appear on the card other
people see (``card_display`` in the ``business`` preferences section). The
choice is enforced here, on the server, so every endpoint that hands a
business to someone else — the public profile, a scanned QR code, search,
a recommendation card — redacts the same fields the same way. The owner
always sees everything (``viewer_is_owner``).
"""

from django.conf import settings

# ---------------------------------------------------------------------------
# Card display preferences
# ---------------------------------------------------------------------------

LOCATION_FULL = "full"
LOCATION_CITY = "city"
LOCATION_HIDDEN = "hidden"
LOCATION_CHOICES = (LOCATION_FULL, LOCATION_CITY, LOCATION_HIDDEN)

#: Sensible defaults for a business: findable and callable, but the owner's
#: own name and the business email stay private until switched on.
CARD_DISPLAY_DEFAULTS = {
    "show_category": True,
    "show_description": True,
    "show_hours": True,
    "show_phone": True,
    "show_email": False,
    "show_website": True,
    "show_owner": False,
    "location": LOCATION_CITY,
}

_BOOL_KEYS = tuple(k for k, v in CARD_DISPLAY_DEFAULTS.items() if isinstance(v, bool))


def _as_bool(value, default):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes", "on"):
            return True
        if v in ("false", "0", "no", "off"):
            return False
    return default


def normalize_card_display(raw, base=None):
    """
    A complete, valid ``card_display`` dict.

    ``raw`` may be partial (a PATCH) — keys it leaves out keep their value
    from ``base`` (the stored settings), then the defaults. Unknown keys are
    dropped and bad values fall back, so a malformed client can never store
    something the redaction below doesn't understand.
    """
    merged = dict(CARD_DISPLAY_DEFAULTS)
    if isinstance(base, dict):
        merged.update({k: v for k, v in base.items() if k in CARD_DISPLAY_DEFAULTS})
    if isinstance(raw, dict):
        merged.update({k: v for k, v in raw.items() if k in CARD_DISPLAY_DEFAULTS})

    out = {k: _as_bool(merged.get(k), CARD_DISPLAY_DEFAULTS[k]) for k in _BOOL_KEYS}
    location = str(merged.get("location") or "").strip().lower()
    out["location"] = location if location in LOCATION_CHOICES else CARD_DISPLAY_DEFAULTS["location"]
    return out


def card_display_of(prefs):
    return normalize_card_display(None, base=(prefs or {}).get("card_display"))


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

VERIFICATION_NOT_SUBMITTED = "not_submitted"
VERIFICATION_UNDER_REVIEW = "under_review"
VERIFICATION_VERIFIED = "verified"
VERIFICATION_REJECTED = "rejected"


def auto_verify_enabled():
    """
    Whether a complete submission is verified straight away.

    Format checks (PAN, GSTIN, GSTIN-contains-PAN, PIN, proof on file) have
    already passed by the time this is asked; what auto-verification skips
    is a person (or a registry lookup) looking at the proof document. Off by
    default: a staff member approves through
    ``POST /api/business/<user_id>/verification/``.
    """
    return bool(getattr(settings, "BUSINESS_AUTO_VERIFY", False))


def verification_status_of(prefs):
    prefs = prefs or {}
    onboarding = prefs.get("onboarding") or {}
    status_val = onboarding.get("verification_status")
    if status_val:
        return status_val
    # Accounts created before step-wise onboarding carry only ``verified``.
    if prefs.get("verified") is True:
        return VERIFICATION_VERIFIED
    return VERIFICATION_NOT_SUBMITTED


def is_verified(prefs):
    """
    Whether to show the verified seal.

    A business that went through step-wise onboarding is verified only once
    approved. One without an onboarding record goes by its ``verified`` flag;
    those from before ``start_unverified`` have none, and keep the seal.
    """
    prefs = prefs or {}
    onboarding = prefs.get("onboarding") or {}
    if onboarding.get("verification_status"):
        return onboarding["verification_status"] == VERIFICATION_VERIFIED
    return bool(prefs.get("verified", True))


def start_unverified(user):
    """[user] is turning into a business without the onboarding: no seal
    until staff approve it. Call before saving ``is_business``."""
    from .user_preferences import get_section_preferences, update_section_preferences

    prefs = get_section_preferences(user.id, "business") or {}
    if not (prefs.get("onboarding") or {}).get("verification_status"):
        update_section_preferences(user.id, "business", {"verified": auto_verify_enabled()})


def shows_seal(user, prefs):
    """Whether a card about [user] sent in a chat gets the seal. [user] may
    be None: a card can name a business that isn't on EXI."""
    return bool(user is not None and user.is_business and is_verified(prefs))


# ---------------------------------------------------------------------------
# Public fields
# ---------------------------------------------------------------------------


def logo_path_of(prefs):
    """Where the business logo is stored; "" when none was uploaded."""
    prefs = prefs or {}
    return prefs.get("logo_path") or ((prefs.get("onboarding") or {}).get("details") or {}).get("logo_path") or ""


def logo_url(request, user, prefs, fallback_to_photo=True):
    """
    The business logo; the owner's photo when no logo was uploaded, unless
    ``fallback_to_photo`` is off. The presented identity turns it off: a
    business without a logo shows its initials, never the owner's own face
    under the business name.
    """
    from .views import _build_media_url  # local: views imports this module

    prefs = prefs or {}
    path = logo_path_of(prefs)
    if path:
        return _build_media_url(request, path)
    if not fallback_to_photo:
        return None
    photo = getattr(user, "profile_photo", None)
    if photo:
        try:
            return request.build_absolute_uri(photo.url) if request else photo.url
        except Exception:
            return None
    return None


def description_of(user, prefs):
    prefs = prefs or {}
    desc = prefs.get("description")
    if not desc:
        desc = ((prefs.get("onboarding") or {}).get("details") or {}).get("short_description")
    return desc or getattr(user, "bio", "") or ""


def _location_line(prefs):
    city = (prefs.get("city") or "").strip()
    state = (prefs.get("state") or "").strip()
    return ", ".join(p for p in (city, state) if p)


def public_business_fields(request, user, prefs, viewer_is_owner=False):
    """
    The contact and location fields of a business as the card allows them.

    Returns keys every public payload shares. A hidden field is returned
    empty (never missing), so clients that read it keep working and simply
    show nothing. ``card_display`` is echoed so a client can tell "hidden"
    from "not filled in".
    """
    prefs = prefs or {}
    display = card_display_of(prefs)
    show_all = bool(viewer_is_owner)

    def allowed(key):
        return show_all or display[key]

    online_only = bool(prefs.get("online_only"))
    full_address = getattr(user, "business_address", "") or ""
    location = LOCATION_FULL if show_all else display["location"]
    if location == LOCATION_FULL:
        address = full_address
        pin_code = prefs.get("pin_code") or ""
    elif location == LOCATION_CITY:
        address = _location_line(prefs) or ("Online" if online_only else "")
        pin_code = ""
    else:
        address = ""
        pin_code = ""

    phone = prefs.get("business_phone") or ""
    categories = prefs.get("categories") or ["General"]
    owner = ((prefs.get("onboarding") or {}).get("verification") or {}).get("owner_name") or ""

    return {
        "category": (categories[0] if categories else "General") if allowed("show_category") else "",
        "categories": categories if allowed("show_category") else [],
        "bio": description_of(user, prefs) if allowed("show_description") else "",
        "description": description_of(user, prefs) if allowed("show_description") else "",
        "business_address": address,
        "address": address,
        "city": (prefs.get("city") or "") if location != LOCATION_HIDDEN else "",
        "state": (prefs.get("state") or "") if location != LOCATION_HIDDEN else "",
        "pin_code": pin_code,
        "online_only": online_only,
        "business_website": (getattr(user, "business_website", "") or "") if allowed("show_website") else "",
        "website": (getattr(user, "business_website", "") or "") if allowed("show_website") else "",
        "phone": phone if allowed("show_phone") else "",
        "business_phone": phone if allowed("show_phone") else "",
        "business_email": (prefs.get("business_email") or "") if allowed("show_email") else "",
        "owner_name": owner if allowed("show_owner") else "",
        "show_hours": allowed("show_hours"),
        "avatar_url": logo_url(request, user, prefs),
        "logo_url": logo_url(request, user, prefs),
        "verification_status": verification_status_of(prefs),
        "is_verified": is_verified(prefs),
        "card_display": display,
    }


# ---------------------------------------------------------------------------
# Presented identity
# ---------------------------------------------------------------------------

#: Key in the ``business`` preferences section. A business owner may speak as
#: their business or as themselves; this is that switch. Absent means the
#: business identity, matching the app's default once a business goes live.
PRESENT_AS_BUSINESS = "present_as_business"


def present_as_business_choice(prefs):
    """The owner's switch as stored, defaulting to the business identity."""
    return _as_bool((prefs or {}).get(PRESENT_AS_BUSINESS), True)


def presents_as_business(user, prefs=None):
    """
    Whether other people should see ``user`` as their business right now.

    Only a live business (``is_business``) with a usable name qualifies, so a
    half-finished or closed business can never mask the person behind it.
    """
    if not getattr(user, "is_business", False):
        return False
    if prefs is None:
        from .user_preferences import get_section_preferences

        prefs = get_section_preferences(user.id, "business") or {}
    if not present_as_business_choice(prefs):
        return False
    return bool(business_name_of(user, prefs))


def business_name_of(user, prefs):
    prefs = prefs or {}
    details = (prefs.get("onboarding") or {}).get("details") or {}
    return (getattr(user, "business_name", "") or details.get("business_name") or "").strip()


def presented_identity(request, user, prefs=None):
    """
    Who ``user`` is to everyone else: ``{"kind": "business", ...}`` while they
    present as their business, otherwise ``{"kind": "personal"}``.

    Every payload that shows one person to another carries this block, so the
    chat list, chat header, calls, search and notifications all agree. The
    personal fields beside it are left untouched: a client that predates this
    block keeps working, and the owner's own views are unaffected.
    """
    if prefs is None:
        from .user_preferences import get_section_preferences

        prefs = get_section_preferences(user.id, "business") or {}
    if not presents_as_business(user, prefs):
        return {"kind": "personal"}
    categories = (prefs or {}).get("categories") or []
    logo = logo_url(request, user, prefs, fallback_to_photo=False)
    return {
        "kind": "business",
        "business_id": user.id,
        "name": business_name_of(user, prefs),
        "logo_url": logo,
        "is_verified": is_verified(prefs),
        "category": categories[0] if categories and card_display_of(prefs)["show_category"] else "",
    }


DAYS_OF_WEEK = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def working_hours_of(prefs):
    """
    The business's weekly hours, ``{"monday": {"open", "close", "is_closed"}}``.

    ``working_hours`` is what ``PATCH business/profile/`` saves. A business
    that only went through onboarding has its hours in the onboarding
    record instead (``onboarding.business_hours``): as its ``working_hours``
    or, from older records, as ``open_days`` / ``open_at`` / ``closes_at``.
    Every card others see reads through here, so they show the same hours
    the owner sees on their own profile.
    """
    prefs = prefs or {}
    saved = prefs.get("working_hours")
    if isinstance(saved, dict) and saved:
        return saved
    record = (prefs.get("onboarding") or {}).get("business_hours") or {}
    nested = record.get("working_hours")
    if isinstance(nested, dict) and nested:
        return nested
    if _as_bool(record.get("open_24_7"), False):
        return {d: {"open": "00:00", "close": "23:59", "is_closed": False, "open_24_7": True} for d in DAYS_OF_WEEK}
    days = [str(d).lower() for d in (record.get("open_days") or [])]
    opens, closes = record.get("open_at") or "", record.get("closes_at") or ""
    if not days or not opens or not closes:
        return {}
    return {d: {"open": opens, "close": closes, "is_closed": d not in days} for d in DAYS_OF_WEEK}


def presented_business_block(request, user, prefs=None, viewer_is_owner=False):
    """
    The business ``user`` presents as, for a card shown inside the app (the
    chat's profile sheet): what the public business page shows, under the
    same display rules, so the sheet draws the business rather than the
    person behind it. ``None`` while they present as themselves.
    """
    if prefs is None:
        from .user_preferences import get_section_preferences

        prefs = get_section_preferences(user.id, "business") or {}
    if not presents_as_business(user, prefs):
        return None
    from .views import _calculate_opening_status  # local: views imports this module

    fields = public_business_fields(request, user, prefs, viewer_is_owner=viewer_is_owner)
    # The face is the logo or nothing (initials), never the owner's photo.
    logo = logo_url(request, user, prefs, fallback_to_photo=False) or ""
    hours = working_hours_of(prefs)
    show_hours = fields["show_hours"]
    return {
        **fields,
        "business_id": user.id,
        "exi_id": user.exi_id,
        "business_name": business_name_of(user, prefs),
        "logo_url": logo,
        "avatar_url": logo,
        "open_24_7": bool(prefs.get("open_24_7")) if show_hours else False,
        "working_hours": hours if show_hours else {},
        "opening_status": _calculate_opening_status(hours) if show_hours else None,
        "catalog": public_catalog(request, prefs),
    }


def public_catalog(request, prefs, limit=None):
    """
    The business's products as other people see them: each with its picture
    links (``image_url`` and ``images[].url``) resolved from where storage
    keeps them, never the raw stored entry, whose pictures are only storage
    paths no client can load.
    """
    from .views import _serialize_product  # local: views imports this module

    products = [p for p in (prefs.get("products") or []) if isinstance(p, dict)]
    if limit is not None:
        products = products[:limit]
    return [_serialize_product(request, p) for p in products]


def presented_name(user):
    """
    The business name while ``user`` presents as their business, else ``""``
    — callers fall back to the personal name they already use.
    """
    if user is None:
        return ""
    if presents_as_business(user):
        from .user_preferences import get_section_preferences

        return business_name_of(user, get_section_preferences(user.id, "business") or {})
    return ""
