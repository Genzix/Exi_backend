"""
Business recommendations from people you know.

When someone recommends a business ("Recommend" on its profile or in its
chat) the app records a :class:`~accounts.models.BusinessEndorsement`. That
record does two jobs:

* it is the recommender's own state, so "Recommended" and their review
  survive a reinstall or a second device, and
* it feeds "<friend> recommends" on the home screen of everyone who knows the
  recommender.

Endpoints
---------

``GET    /api/business/<ident>/endorsement/``   your endorsement, or 404
``PUT    /api/business/<ident>/endorsement/``   recommend / edit your review
``DELETE /api/business/<ident>/endorsement/``   withdraw
``GET    /api/business/endorsements/mine/``     everything you recommend
``GET    /api/discovery/friend-recommendations/``  the home-screen feed

``<ident>`` is a business's user id or exi ID.

How the feed decides
--------------------

"People you know" is your address book (matched by saved user id, exi ID or
the last 10 digits of the number) plus the people you share a direct chat
with. It has to be mutual, the way statuses work: saving a stranger's number
is not enough to see what they recommend — they must have saved yours too,
or you must already chat. Blocks in either direction remove someone entirely.

Each business your contacts recommend becomes one card, however many of them
recommend it. Cards are ranked by a score summed over those recommenders:

    weight = tie strength × rating factor × recency decay

* tie strength: saved *and* chatted 1.3, saved 1.15, chat only 1.0
* rating factor: unrated 1.0, 3★ 0.9, 4★ 1.15, 5★ 1.3 — a 1–2★ "recommend"
  is a complaint, never shown
* recency: halves every 14 days, nothing older than 90 days

plus a small nudge for a live offer. Businesses you already recommend, your
own business and closed businesses are left out: the feed is for discovery.

Telling the business
--------------------

The business hears about every new recommendation and every real change to a
review — low ratings included, since that is feedback it can act on — as an
in-app notification and a push, with "Say thanks" to message the person
back. Saving a review that did not change sends nothing, and a run of edits
within :data:`NOTIFY_COALESCE` updates the one unread notification instead
of stacking new ones (and pushes only once). Nothing is sent across a block.

The picture on a card is the business's first available product with a photo,
else its logo, else nothing (the app draws initials) — never the owner's own
face standing in for the business.
"""

import math
import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from . import business_card
from .contact_discovery import _owner_saved_requester, phone_key
from .models import BlockedUser, BusinessEndorsement
from .user_preferences import get_section_preferences, update_section_preferences

User = get_user_model()

MAX_TAGS = 3
MAX_TAG_LENGTH = 40
MAX_NOTE_LENGTH = 140
# How long a recommendation shows on friends' home feeds, in hours: the
# recommender picks one. A day when they don't say (older apps).
FEED_DURATIONS_HOURS = (3, 6, 24)
DEFAULT_FEED_HOURS = 24
#: Ratings from 1 up to (not including) this are private feedback, not a
#: recommendation; the app enforces the same line before posting anywhere.
MIN_PUBLIC_RATING = 3

FEED_WINDOW_DAYS = 90
FEED_HALF_LIFE_DAYS = 14
FEED_DEFAULT_LIMIT = 10
FEED_MAX_LIMIT = 30
#: Recommenders listed per card; the rest are only counted.
FEED_RECOMMENDERS_SHOWN = 3

TIE_SAVED_AND_CHATTED = 1.3
TIE_SAVED = 1.15
TIE_CHATTED = 1.0
OFFER_BONUS = 0.15

_RATING_FACTOR = {0: 1.0, 3: 0.9, 4: 1.15, 5: 1.3}

#: The notification's ``data.type``; the app keys "Say thanks" off it.
NOTIFY_TYPE = "business_recommendation"
#: Edits this close to an unread notification update it in place.
NOTIFY_COALESCE = timedelta(minutes=10)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_business(ident):
    ident = str(ident or "").strip()
    if not ident:
        return None
    user = None
    if ident.isdigit():
        user = User.objects.filter(id=int(ident)).first()
    if user is None:
        user = User.objects.filter(exi_id__iexact=ident).first()
    if user is None or not user.is_active or not user.is_business:
        return None
    return user


def _blocked_between(user, other_ids):
    """Ids among ``other_ids`` with a block either way with ``user``."""
    if not other_ids:
        return set()
    out = set()
    for a, b in BlockedUser.objects.filter(
        Q(blocker=user, blocked_id__in=other_ids) | Q(blocked=user, blocker_id__in=other_ids)
    ).values_list("blocker_id", "blocked_id"):
        out.add(b if a == user.id else a)
    return out


def _saved_name(entry):
    name = (entry.get("name") or "").strip()
    if name:
        return name
    return f"{entry.get('first_name') or ''} {entry.get('last_name') or ''}".strip()


def known_people(user, keep=None):
    """
    Everyone ``user`` knows, as ``{user_id: {"tie": float, "saved_name": str}}``.

    ``keep``, given the candidate ids, returns the ones worth keeping; it runs
    before the mutual check, which reads each one-sided contact's address
    book. The feed keeps only contacts who recommend something, so that cost
    tracks recommenders, not the size of the viewer's address book.

    Address-book entries are matched in batched queries (saved user id, exi
    ID, last 10 digits of the number); direct chat partners are added on top.
    A chat partner counts even when their account runs a business: the
    owner is still a person you talk to.
    """
    from chats.models import ConversationParticipant

    saved = {}  # user id -> name as the viewer saved it
    by_exi, by_phone = {}, {}
    contacts = get_section_preferences(user.id, "contacts") or {}
    for c in contacts.get("contact_list", []) or []:
        if not isinstance(c, dict):
            continue
        name = _saved_name(c)
        uid = c.get("matched_user_id")
        if uid:
            try:
                saved.setdefault(int(uid), name)
                continue
            except (TypeError, ValueError):
                pass
        exi = (c.get("exi_id") or "").strip().lower()
        if exi:
            by_exi.setdefault(exi, name)
            continue
        key = phone_key(c.get("phone_number") or c.get("phone"))
        if key:
            by_phone.setdefault(key, name)

    if by_exi:
        q = Q()
        for e in by_exi:
            q |= Q(exi_id__iexact=e)
        for uid, exi in User.objects.filter(q, is_active=True).values_list("id", "exi_id"):
            saved.setdefault(uid, by_exi.get((exi or "").lower(), ""))
    if by_phone:
        from django.db.models.functions import Right

        rows = (
            User.objects.filter(is_active=True, phone__isnull=False)
            .exclude(phone="")
            .annotate(tail=Right("phone", 10))
            .filter(tail__in=list(by_phone))
            .values_list("id", "tail")
        )
        for uid, tail in rows:
            saved.setdefault(uid, by_phone.get(tail, ""))

    my_convs = ConversationParticipant.objects.filter(
        user=user, conversation__type="direct", deleted_at__isnull=True
    ).values_list("conversation_id", flat=True)
    chatted = set(
        ConversationParticipant.objects.filter(conversation_id__in=list(my_convs))
        .exclude(user=user)
        .filter(user__is_active=True)
        .values_list("user_id", flat=True)
    )

    saved.pop(user.id, None)
    chatted.discard(user.id)
    if keep is not None:
        wanted = set(keep(list(set(saved) | chatted)))
        saved = {uid: n for uid, n in saved.items() if uid in wanted}
        chatted &= wanted

    # Saved but never chatted: only if they saved you back.
    my_key = phone_key(user.phone)
    one_sided = [uid for uid in saved if uid not in chatted]
    if one_sided:
        for other in User.objects.filter(id__in=one_sided):
            if not _owner_saved_requester(other, my_key):
                saved.pop(other.id, None)

    people = {}
    for uid in set(saved) | chatted:
        if uid in saved and uid in chatted:
            tie = TIE_SAVED_AND_CHATTED
        elif uid in saved:
            tie = TIE_SAVED
        else:
            tie = TIE_CHATTED
        people[uid] = {"tie": tie, "saved_name": saved.get(uid, "")}

    for uid in _blocked_between(user, list(people)):
        people.pop(uid, None)
    return people


def _absolute(request, url):
    url = (url or "").strip()
    if not url:
        return None
    if url.startswith("/") and request is not None:
        return request.build_absolute_uri(url)
    return url


def _avatar(request, user):
    photo = getattr(user, "profile_photo", None)
    if not photo:
        return None
    try:
        return request.build_absolute_uri(photo.url) if request else photo.url
    except Exception:
        return None


def _active_offers(prefs, now_iso):
    offers = [o for o in (prefs.get("offers") or []) if isinstance(o, dict)]
    return [
        o for o in offers
        if (not o.get("expires_at") or str(o["expires_at"]) > now_iso)
        and (not o.get("valid_from") or str(o["valid_from"]) <= now_iso)
    ]


def _number(value):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 and math.isfinite(n) else None


def offer_label(offer):
    """"10% off", "₹200 off", or the offer's own title."""
    pct = _number(offer.get("discount_percent"))
    if pct:
        return f"{pct:g}% off"
    amount = _number(offer.get("discount_amount"))
    if amount:
        return f"₹{amount:g} off"
    return (offer.get("title") or "").strip() or None


def _best_offer(prefs, now_iso):
    offers = _active_offers(prefs, now_iso)
    if not offers:
        return None
    # Biggest percentage first, then biggest flat amount, then newest.
    offers.sort(
        key=lambda o: (
            _number(o.get("discount_percent")) or 0,
            _number(o.get("discount_amount")) or 0,
            str(o.get("created_at") or ""),
        ),
        reverse=True,
    )
    best = offers[0]
    label = offer_label(best)
    if not label:
        return None
    return {
        "id": best.get("id"),
        "title": (best.get("title") or "").strip(),
        "label": label,
        "promo_code": best.get("promo_code") or "",
        "expires_at": best.get("expires_at"),
    }


def card_media(request, user, prefs):
    """
    The picture for a business card: a product photo, else the logo.

    Products are taken in the order the owner listed them, skipping ones
    marked unavailable, so the owner decides which one leads.
    """
    from .views import _serialize_product  # local: views imports this module
    from . import image_thumbs

    for raw in prefs.get("products") or []:
        if not isinstance(raw, dict) or raw.get("is_available") is False:
            continue
        if not (raw.get("image_path") or raw.get("image_url") or raw.get("images")):
            continue
        # Only the product that leads is signed and thumbnailed, not the
        # whole catalogue for every card in the feed.
        product = _serialize_product(request, raw)
        url = _absolute(request, product.get("image_url"))
        if url:
            return {
                "kind": "product",
                "url": url,
                "thumb_url": _absolute(request, product.get("thumbnail_url")) or url,
                "product_id": product.get("id"),
                "product_name": (product.get("name") or "").strip(),
                "price": str(product.get("price") or ""),
                "currency": product.get("currency") or "INR",
            }
    logo = business_card.logo_url(request, user, prefs, fallback_to_photo=False)
    if logo:
        logo_path = business_card.logo_path_of(prefs)
        thumb = image_thumbs.thumb_url(request, logo_path) if logo_path else ""
        return {"kind": "logo", "url": logo, "thumb_url": thumb or logo}
    return {"kind": "none", "url": None}


def _business_name(user, prefs):
    return (
        business_card.business_name_of(user, prefs)
        or user.display_name
        or user.username
    )


def _clean_tags(raw):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("tags must be a list of strings.")
    out = []
    for t in raw:
        t = str(t or "").strip()[:MAX_TAG_LENGTH]
        if t and t.lower() not in (x.lower() for x in out):
            out.append(t)
    if len(out) > MAX_TAGS:
        raise ValueError(f"At most {MAX_TAGS} tags.")
    return out


def _clean_rating(raw):
    if raw in (None, ""):
        return 0
    try:
        rating = int(raw)
    except (TypeError, ValueError):
        raise ValueError("rating must be a whole number from 0 to 5.")
    if not 0 <= rating <= 5:
        raise ValueError("rating must be a whole number from 0 to 5.")
    return rating


def _bump_count(business_id, delta):
    prefs = get_section_preferences(business_id, "business") or {}
    prefs["recommendation_count"] = max(0, int(prefs.get("recommendation_count", 0) or 0) + delta)
    update_section_preferences(business_id, "business", prefs)


def _clean_duration(raw):
    """``duration_hours`` as sent: one of FEED_DURATIONS_HOURS, or None when
    it wasn't. Anything else is refused with ValueError."""
    if raw in (None, ""):
        return None
    try:
        hours = int(raw)
    except (TypeError, ValueError):
        hours = None
    if hours not in FEED_DURATIONS_HOURS:
        choices = ", ".join(str(h) for h in FEED_DURATIONS_HOURS)
        raise ValueError(f"duration_hours must be one of {choices}.")
    return hours


def _on_feed(now):
    """Recommendations still on friends' feeds at [now]."""
    return Q(feed_until__isnull=True) | Q(feed_until__gt=now)


def serialize_endorsement(request, e, prefs=None):
    biz = e.business
    prefs = prefs if prefs is not None else (get_section_preferences(biz.id, "business") or {})
    return {
        "business_id": biz.id,
        "business_exi_id": biz.exi_id,
        "business_name": _business_name(biz, prefs),
        "logo_url": business_card.logo_url(request, biz, prefs, fallback_to_photo=False),
        "rating": e.rating,
        "tags": list(e.tags or []),
        "note": e.note,
        "duration_hours": e.duration_hours,
        "feed_until": e.feed_until.isoformat() if e.feed_until else None,
        "duration_options_hours": list(FEED_DURATIONS_HOURS),
        "created_at": e.created_at.isoformat(),
        "updated_at": e.updated_at.isoformat(),
    }


# ---------------------------------------------------------------------------
# Telling the business
# ---------------------------------------------------------------------------


def _stars(rating):
    return "★" * rating + "☆" * (5 - rating) if rating else ""


def _notification_text(recommender, business, e, created):
    who = _display_name(recommender)
    biz_prefs = get_section_preferences(business.id, "business") or {}
    biz_name = _business_name(business, biz_prefs)
    if e.rating and e.rating < MIN_PUBLIC_RATING:
        title = f"{who} left {biz_name} a {e.rating}★ review"
    elif created:
        title = f"{who} recommended {biz_name}"
    else:
        title = f"{who} updated their review of {biz_name}"
    parts = []
    if e.rating:
        parts.append(_stars(e.rating))
    if e.note:
        parts.append(f"“{e.note}”")
    elif e.tags:
        parts.append(", ".join(e.tags))
    body = " · ".join(parts) or "Say thanks — send them a message."
    return title[:120], body[:255]


def notify_business(request, e, created):
    """
    Tells the business about [e]. Never raises: a recommendation must not
    fail because a push did.
    """
    try:
        from chats.models import ConversationParticipant, Notification
        from chats.serializers import NotificationSerializer
        from chats.utils import broadcast_notification, create_notification, get_badge_count

        recommender, business = e.recommender, e.business
        if _blocked_between(business, [recommender.id]):
            return None

        mine = ConversationParticipant.objects.filter(
            user=business, conversation__type="direct"
        ).values_list("conversation_id", flat=True)
        conv_id = (
            ConversationParticipant.objects.filter(
                conversation_id__in=list(mine), user=recommender
            )
            .values_list("conversation_id", flat=True)
            .first()
        )
        title, body = _notification_text(recommender, business, e, created)
        data = {
            "type": NOTIFY_TYPE,
            "recommender_id": recommender.id,
            "recommender_exi_id": recommender.exi_id,
            "recommender_name": _display_name(recommender),
            "business_id": business.id,
            "rating": e.rating,
            "tags": list(e.tags or []),
            "note": e.note,
            "chat_id": str(conv_id) if conv_id else "",
        }

        # A quick run of edits: refresh the unread one, push nothing new.
        recent = (
            Notification.objects.filter(
                recipient=business,
                sender=recommender,
                is_read=False,
                created_at__gte=timezone.now() - NOTIFY_COALESCE,
                data__type=NOTIFY_TYPE,
            )
            .order_by("-created_at")
            .first()
        )
        if recent is not None:
            recent.title, recent.body, recent.data = title, body, data
            recent.save(update_fields=["title", "body", "data"])
            broadcast_notification(
                business.id, NotificationSerializer(recent).data, get_badge_count(business)
            )
            return recent

        return create_notification(
            recipient=business,
            sender=recommender,
            notification_type="system",
            title=title,
            body=body,
            data=data,
            rich_data={
                "recommender_exi_id": recommender.exi_id or "",
                "action_label": "Say thanks",
            },
        )
    except Exception:  # pragma: no cover - logged, never fatal
        import logging

        logging.getLogger(__name__).exception("Recommendation notification failed")
        return None


def broadcast_feed_changed(recommender):
    """
    Tells everyone who might see [recommender]'s picks to fetch their home
    feed again (`friend_recommendations_changed` on `ws/calls/`), so a
    friend's card appears or goes while their app is open. The audience is
    the recommender's own contacts and chat partners: with the mutual rule,
    nobody outside it can see their picks. Sent after commit; never raises.
    """

    def send():
        try:
            from chats.utils import broadcast_to_user

            from .live_notes import _get_live_note_audience_user_ids

            for uid in _get_live_note_audience_user_ids(recommender):
                broadcast_to_user(
                    uid,
                    "friend_recommendations_changed",
                    {"recommender_id": recommender.id},
                )
        except Exception:  # pragma: no cover
            import logging

            logging.getLogger(__name__).exception("Feed broadcast failed")

    transaction.on_commit(send)


# ---------------------------------------------------------------------------
# Your own endorsement
# ---------------------------------------------------------------------------


class BusinessEndorsementView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def _target(self, request, business_identifier):
        biz = _resolve_business(business_identifier)
        if biz is None:
            return None, Response({"detail": "Business not found."}, status=status.HTTP_404_NOT_FOUND)
        if biz.id == request.user.id:
            return None, Response(
                {"detail": "You can't recommend your own business."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if _blocked_between(request.user, [biz.id]):
            return None, Response({"detail": "Business not found."}, status=status.HTTP_404_NOT_FOUND)
        return biz, None

    def get(self, request, business_identifier):
        biz, error = self._target(request, business_identifier)
        if error:
            return error
        e = BusinessEndorsement.objects.filter(recommender=request.user, business=biz).first()
        if e is None:
            return Response({"recommended": False}, status=status.HTTP_404_NOT_FOUND)
        return Response({"recommended": True, **serialize_endorsement(request, e)})

    def put(self, request, business_identifier):
        biz, error = self._target(request, business_identifier)
        if error:
            return error
        data = request.data if isinstance(request.data, dict) else {}
        try:
            rating = _clean_rating(data.get("rating"))
            tags = _clean_tags(data.get("tags"))
            hours = _clean_duration(data.get("duration_hours"))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        note = str(data.get("note") or "").strip()[:MAX_NOTE_LENGTH]

        existing = (
            BusinessEndorsement.objects.filter(recommender=request.user, business=biz)
            .values_list("rating", "tags", "note", "duration_hours")
            .first()
        )
        before = existing[:3] if existing else None
        # Not said: the one picked before, else a day.
        if hours is None:
            hours = (existing[3] if existing else None) or DEFAULT_FEED_HOURS
        fields = {"rating": rating, "tags": tags, "note": note, "duration_hours": hours}
        # News goes back on the feed for its full window; re-saving the
        # same thing leaves the clock alone.
        if before != (rating, tags, note) or (existing and existing[3] != hours):
            fields["feed_until"] = timezone.now() + timedelta(hours=hours)
        created = False
        try:
            with transaction.atomic():
                e, created = BusinessEndorsement.objects.update_or_create(
                    recommender=request.user,
                    business=biz,
                    defaults=fields,
                )
        except IntegrityError:
            # Two devices recommending at once: the other one won, so update it.
            e = BusinessEndorsement.objects.get(recommender=request.user, business=biz)
            for key, value in fields.items():
                setattr(e, key, value)
            e.save(update_fields=[*fields, "updated_at"])
        if created:
            _bump_count(biz.id, +1)
        # Only news is news: re-saving the same review tells nobody.
        if before is None or before != (rating, tags, note):
            notify_business(request, e, created=before is None)
            broadcast_feed_changed(request.user)
        return Response(
            {"recommended": True, "created": created, **serialize_endorsement(request, e)},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def delete(self, request, business_identifier):
        biz = _resolve_business(business_identifier)
        if biz is None:
            # Withdrawing from a business that has since closed is still a
            # success from the client's point of view.
            return Response(status=status.HTTP_204_NO_CONTENT)
        deleted, _ = BusinessEndorsement.objects.filter(
            recommender=request.user, business=biz
        ).delete()
        if deleted:
            _bump_count(biz.id, -1)
            broadcast_feed_changed(request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


#: Faces returned with a business's "people you know recommend this".
KNOWN_RECOMMENDERS_SHOWN = 3


def _public_endorsements(business):
    """Endorsements of ``business`` that count as recommendations: unrated
    or rated :data:`MIN_PUBLIC_RATING` and up. A 1–2★ review is private
    feedback to the business, never social proof."""
    return BusinessEndorsement.objects.filter(business=business, recommender__is_active=True).filter(
        Q(rating=0) | Q(rating__gte=MIN_PUBLIC_RATING)
    )


def recommendation_count(business):
    """How many people publicly recommend ``business``, from the rows
    themselves rather than the denormalised counter, which can drift."""
    return _public_endorsements(business).count()


def known_recommenders_for(request, viewer, business):
    """
    "<N> you know recommend this" for ``viewer`` on ``business``'s card::

        {"count": 9, "you_recommend": false,
         "recommenders": [{"user_id", "name", "avatar_url"}, …]}

    ``count`` and ``recommenders`` are the people the viewer knows (the same
    mutual circle the home feed uses), never the viewer themselves; the
    faces lead with the strongest ties and most recent recommendations.
    Anonymous viewers, and the business looking at itself, get nothing.
    """
    if viewer is None or not getattr(viewer, "is_authenticated", False) or viewer.id == business.id:
        return None
    rows = {
        e.recommender_id: e
        for e in _public_endorsements(business).exclude(recommender=viewer).select_related("recommender")
    }
    you = BusinessEndorsement.objects.filter(recommender=viewer, business=business).exists()
    if not rows:
        return {"count": 0, "you_recommend": you, "recommenders": []}
    people = known_people(viewer, keep=lambda ids: [i for i in ids if i in rows])
    ranked = sorted(
        (rows[uid] for uid in people if uid in rows),
        key=lambda e: (people[e.recommender_id]["tie"], e.updated_at),
        reverse=True,
    )
    shown = []
    for e in ranked[:KNOWN_RECOMMENDERS_SHOWN]:
        u = e.recommender
        shown.append({
            "user_id": u.id,
            # The name the viewer saved them under reads most familiar.
            "name": people[u.id]["saved_name"] or _display_name(u),
            "avatar_url": _avatar(request, u),
        })
    return {"count": len(ranked), "you_recommend": you, "recommenders": shown}


class MyEndorsementsView(APIView):
    """``GET /api/business/endorsements/mine/`` — what you recommend."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        rows = (
            BusinessEndorsement.objects.filter(
                recommender=request.user, business__is_active=True, business__is_business=True
            )
            .select_related("business")
            .order_by("-updated_at")
        )
        now = timezone.now()
        results = []
        for e in rows:
            prefs = get_section_preferences(e.business_id, "business") or {}
            results.append({
                **serialize_endorsement(request, e, prefs),
                "card": own_card(request, e, prefs, now),
            })
        return Response({"count": len(results), "results": results})


# ---------------------------------------------------------------------------
# The home-screen feed
# ---------------------------------------------------------------------------


def _decay(age):
    days = max(age.total_seconds(), 0) / 86400
    return 0.5 ** (days / FEED_HALF_LIFE_DAYS)


def _display_name(user):
    return user.display_name or user.full_name or user.username


def _card_business(request, biz, prefs):
    """The business part of a home-screen card."""
    public = business_card.public_business_fields(request, biz, prefs)
    return {
        "id": biz.id,
        "exi_id": biz.exi_id,
        "name": _business_name(biz, prefs),
        "category": public["category"],
        "city": public["city"],
        "logo_url": business_card.logo_url(request, biz, prefs, fallback_to_photo=False),
        "is_verified": public["is_verified"],
    }


def own_card(request, e, prefs, now):
    """
    What friends' home screens show for [e], for the recommender's own
    ("You Recommend"). None once friends no longer see it: its time is up,
    or it is a private 1-2★ review.
    """
    if e.rating and e.rating < MIN_PUBLIC_RATING:
        return None
    if e.feed_until is not None and e.feed_until <= now:
        return None
    if e.updated_at < now - timedelta(days=FEED_WINDOW_DAYS):
        return None
    return {
        "business": _card_business(request, e.business, prefs),
        "media": card_media(request, e.business, prefs),
        "offer": _best_offer(prefs, now.isoformat()),
    }


def build_friend_feed(request, viewer, limit=FEED_DEFAULT_LIMIT):
    now = timezone.now()
    since = now - timedelta(days=FEED_WINDOW_DAYS)
    live = (
        BusinessEndorsement.objects.filter(
            _on_feed(now),
            updated_at__gte=since,
            business__is_active=True,
            business__is_business=True,
            recommender__is_active=True,
        )
        .exclude(business=viewer)
        .exclude(recommender=viewer)
        .exclude(rating__gte=1, rating__lt=MIN_PUBLIC_RATING)
    )
    people = known_people(
        viewer,
        keep=lambda ids: live.filter(recommender_id__in=ids)
        .values_list("recommender_id", flat=True)
        .distinct(),
    )
    if not people:
        return []
    rows = list(
        live.filter(recommender_id__in=list(people)).select_related("recommender", "business")
    )
    if not rows:
        return []

    mine = set(
        BusinessEndorsement.objects.filter(recommender=viewer).values_list("business_id", flat=True)
    )
    blocked_biz = _blocked_between(viewer, list({e.business_id for e in rows}))

    grouped = {}
    for e in rows:
        if e.business_id in mine or e.business_id in blocked_biz:
            continue
        grouped.setdefault(e.business_id, []).append(e)
    if not grouped:
        return []

    from chats.models import ConversationParticipant

    biz_ids = list(grouped)
    my_convs = ConversationParticipant.objects.filter(
        user=viewer, conversation__type="direct", deleted_at__isnull=True
    ).values_list("conversation_id", flat=True)
    conv_with = dict(
        ConversationParticipant.objects.filter(
            conversation_id__in=list(my_convs), user_id__in=biz_ids
        ).values_list("user_id", "conversation_id")
    )

    now_iso = now.isoformat()
    cards = []
    for biz_id, endorsements in grouped.items():
        biz = endorsements[0].business
        prefs = get_section_preferences(biz.id, "business") or {}

        def weight(e):
            tie = people[e.recommender_id]["tie"]
            return tie * _RATING_FACTOR.get(e.rating, 1.0) * _decay(now - e.updated_at)

        # Closest, warmest, most recent first: that person leads the card.
        endorsements.sort(key=lambda e: (weight(e), e.updated_at), reverse=True)
        offer = _best_offer(prefs, now_iso)
        score = sum(weight(e) for e in endorsements) + (OFFER_BONUS if offer else 0)

        rated = [e.rating for e in endorsements if e.rating]
        recommenders = []
        for e in endorsements[:FEED_RECOMMENDERS_SHOWN]:
            r = e.recommender
            saved = people[r.id]["saved_name"]
            recommenders.append({
                "user_id": r.id,
                "exi_id": r.exi_id,
                "name": saved or _display_name(r),
                "avatar_url": _avatar(request, r),
                "rating": e.rating,
                "tags": list(e.tags or []),
                "note": e.note,
                "recommended_at": e.updated_at.isoformat(),
                "feed_until": e.feed_until.isoformat() if e.feed_until else None,
            })

        conv = conv_with.get(biz.id)
        cards.append({
            "business": _card_business(request, biz, prefs),
            "media": card_media(request, biz, prefs),
            "offer": offer,
            "recommenders": recommenders,
            "recommender_count": len(endorsements),
            "average_rating": round(sum(rated) / len(rated), 1) if rated else None,
            "conversation_id": str(conv) if conv else None,
            "recommended_at": max(e.updated_at for e in endorsements).isoformat(),
            "score": round(score, 4),
        })

    cards.sort(key=lambda c: (c["score"], c["recommended_at"]), reverse=True)
    return cards[:limit]


class FriendRecommendationsView(APIView):
    """``GET /api/discovery/friend-recommendations/?limit=10``"""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        raw = request.query_params.get("limit")
        limit = FEED_DEFAULT_LIMIT
        if raw and re.fullmatch(r"\d{1,3}", raw):
            limit = max(1, min(int(raw), FEED_MAX_LIMIT))
        results = build_friend_feed(request, request.user, limit=limit)
        return Response({"count": len(results), "results": results})
