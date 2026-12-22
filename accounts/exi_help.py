import math
import uuid
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

VALID_AUDIENCES = ("friends", "friends_of_friends", "everyone")
VALID_STATUSES = ("OPEN", "ACCEPTED", "IN_PROGRESS", "COMPLETED", "CANCELLED", "EXPIRED")
MAX_ADDRESS_LEN = 2000
STORE_KEY = "exi_help_requests"


def _get_all_offers():
    from .views import get_section_preferences
    data = get_section_preferences(0, STORE_KEY) or {}
    return data.get("items") or []


def _save_all_offers(items):
    from .views import update_section_preferences
    update_section_preferences(0, STORE_KEY, {"items": items[:500]})


def _haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _friend_ids(user_id):
    from .views import get_section_preferences
    contacts = (get_section_preferences(user_id, "contacts") or {}).get("contact_list") or []
    return {c.get("matched_user_id") for c in contacts if c.get("matched_user_id")}


def _can_view_audience(viewer_id, owner_id, audience):
    if viewer_id == owner_id or audience == "everyone":
        return True
    owner_friends = _friend_ids(owner_id)
    if viewer_id in owner_friends:
        return True
    if audience == "friends_of_friends":
        for fid in owner_friends:
            if viewer_id in _friend_ids(fid):
                return True
    return False


def _serialize_offer(offer, viewer_id):
    is_owner = offer.get("owner_id") == viewer_id
    approved_ids = set(offer.get("approved_address_user_ids") or [])
    can_see_exact = is_owner or (viewer_id in approved_ids)

    out = {
        "id": offer["id"],
        "owner_id": offer["owner_id"],
        "title": offer.get("title", ""),
        "description": offer.get("description", ""),
        "category": offer.get("category", "general"),
        "audience": offer.get("audience", "everyone"),
        "radius_km": offer.get("radius_km"),
        "approximate_area": offer.get("approximate_area", ""),
        "status": offer.get("status", "OPEN"),
        "responders": offer.get("responders") or [],
        "address_access_granted": can_see_exact,
        "created_at": offer.get("created_at"),
        "updated_at": offer.get("updated_at"),
    }
    if can_see_exact:
        out["exact_address"] = offer.get("exact_address", "")
        out["latitude"] = offer.get("latitude")
        out["longitude"] = offer.get("longitude")
    return out


class OfferHelpListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        items = _get_all_offers()
        lat_raw = request.query_params.get("lat")
        lng_raw = request.query_params.get("lng")
        viewer_lat = float(lat_raw) if lat_raw is not None else None
        viewer_lng = float(lng_raw) if lng_raw is not None else None

        visible = []
        for offer in items:
            if not _can_view_audience(request.user.id, offer.get("owner_id"), offer.get("audience", "everyone")):
                continue
            radius_km = offer.get("radius_km")
            o_lat = offer.get("latitude")
            o_lng = offer.get("longitude")
            if (
                offer.get("owner_id") != request.user.id
                and radius_km is not None
                and viewer_lat is not None
                and viewer_lng is not None
                and o_lat is not None
                and o_lng is not None
            ):
                if _haversine_km(viewer_lat, viewer_lng, float(o_lat), float(o_lng)) > float(radius_km):
                    continue
            visible.append(_serialize_offer(offer, request.user.id))

        return Response({"count": len(visible), "items": visible})

    def post(self, request):
        title = (request.data.get("title") or "").strip()
        if not title:
            return Response({"detail": "title is required."}, status=status.HTTP_400_BAD_REQUEST)

        audience = (request.data.get("audience") or "everyone").strip().lower()
        if audience not in VALID_AUDIENCES:
            return Response({"detail": "Invalid audience."}, status=status.HTTP_400_BAD_REQUEST)

        exact_address = (request.data.get("exact_address") or request.data.get("address") or "").strip()
        if len(exact_address) > MAX_ADDRESS_LEN:
            return Response({"detail": f"Address must be at most {MAX_ADDRESS_LEN} characters."}, status=status.HTTP_400_BAD_REQUEST)

        radius_km = request.data.get("radius_km")
        lat = request.data.get("latitude")
        lng = request.data.get("longitude")
        now_iso = timezone.now().isoformat()

        offer = {
            "id": f"help-{uuid.uuid4().hex[:10]}",
            "owner_id": request.user.id,
            "title": title,
            "description": (request.data.get("description") or "").strip(),
            "category": (request.data.get("category") or "general").strip().lower(),
            "audience": audience,
            "radius_km": float(radius_km) if radius_km is not None else None,
            "approximate_area": (request.data.get("approximate_area") or request.data.get("location") or "").strip(),
            "exact_address": exact_address,
            "latitude": float(lat) if lat is not None else None,
            "longitude": float(lng) if lng is not None else None,
            "status": "OPEN",
            "responders": [],
            "approved_address_user_ids": [],
            "pending_address_user_ids": [],
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        items = _get_all_offers()
        items.insert(0, offer)
        _save_all_offers(items)
        return Response(_serialize_offer(offer, request.user.id), status=status.HTTP_201_CREATED)


class OfferHelpDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, offer_id):
        items = _get_all_offers()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        if not _can_view_audience(request.user.id, offer.get("owner_id"), offer.get("audience", "everyone")):
            return Response({"detail": "Not authorized to view this help request."}, status=status.HTTP_403_FORBIDDEN)
        return Response(_serialize_offer(offer, request.user.id))

    def patch(self, request, offer_id):
        items = _get_all_offers()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        if offer.get("owner_id") != request.user.id:
            return Response({"detail": "Only the requester can update this help request."}, status=status.HTTP_403_FORBIDDEN)

        new_status = (request.data.get("status") or "").strip().upper()
        if new_status:
            if new_status not in VALID_STATUSES:
                return Response({"detail": "Invalid status."}, status=status.HTTP_400_BAD_REQUEST)
            offer["status"] = new_status
        offer["updated_at"] = timezone.now().isoformat()
        _save_all_offers(items)
        return Response(_serialize_offer(offer, request.user.id))

    def delete(self, request, offer_id):
        items = _get_all_offers()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        if offer.get("owner_id") != request.user.id:
            return Response({"detail": "Only the requester can delete this help request."}, status=status.HTTP_403_FORBIDDEN)
        items = [o for o in items if o.get("id") != offer_id]
        _save_all_offers(items)
        return Response(status=status.HTTP_204_NO_CONTENT)


class OfferHelpRespondView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, offer_id):
        items = _get_all_offers()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        if offer.get("status") not in ("OPEN", "ACCEPTED"):
            return Response({"detail": "Help request is no longer open."}, status=status.HTTP_400_BAD_REQUEST)

        responder = {
            "id": f"resp-{uuid.uuid4().hex[:8]}",
            "user_id": request.user.id,
            "message": (request.data.get("message") or "").strip(),
            "status": "pending",
            "created_at": timezone.now().isoformat(),
        }
        offer.setdefault("responders", []).append(responder)
        offer["updated_at"] = timezone.now().isoformat()
        _save_all_offers(items)
        return Response(responder, status=status.HTTP_201_CREATED)


class OfferHelpResponderView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, offer_id, responder_id):
        items = _get_all_offers()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer or offer.get("owner_id") != request.user.id:
            return Response({"detail": "Not found or forbidden."}, status=status.HTTP_404_NOT_FOUND)

        decision = (request.data.get("action") or "").strip().lower()
        if decision not in ("accept", "reject"):
            return Response({"detail": "action must be 'accept' or 'reject'."}, status=status.HTTP_400_BAD_REQUEST)

        resp = next((r for r in (offer.get("responders") or []) if r.get("id") == responder_id), None)
        if not resp:
            return Response({"detail": "Responder not found."}, status=status.HTTP_404_NOT_FOUND)

        resp["status"] = "accepted" if decision == "accept" else "rejected"
        if decision == "accept":
            offer["status"] = "ACCEPTED"
        offer["updated_at"] = timezone.now().isoformat()
        _save_all_offers(items)
        return Response(_serialize_offer(offer, request.user.id))


class OfferHelpAddressAccessView(APIView):
    """
    POST /api/community/offer-help/<offer_id>/address-access/
    Helper: {"action": "request"}
    Requester: {"action": "approve" | "reject" | "revoke", "user_id": <helper_id>}
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, offer_id):
        items = _get_all_offers()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)

        action = (request.data.get("action") or "").strip().lower()
        if action == "request":
            pending = offer.setdefault("pending_address_user_ids", [])
            if request.user.id not in pending:
                pending.append(request.user.id)
            _save_all_offers(items)
            return Response({"requested": True, "offer_id": offer_id})

        if offer.get("owner_id") != request.user.id:
            return Response({"detail": "Only the requester can manage address access."}, status=status.HTTP_403_FORBIDDEN)

        target_uid = request.data.get("user_id")
        if not target_uid:
            return Response({"detail": "user_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        target_uid = int(target_uid)

        approved = offer.setdefault("approved_address_user_ids", [])
        pending = offer.setdefault("pending_address_user_ids", [])
        if target_uid in pending:
            pending.remove(target_uid)

        if action == "approve":
            if target_uid not in approved:
                approved.append(target_uid)
        elif action in ("reject", "revoke"):
            if target_uid in approved:
                approved.remove(target_uid)
        else:
            return Response({"detail": "Invalid action."}, status=status.HTTP_400_BAD_REQUEST)

        _save_all_offers(items)
        return Response({"ok": True, "approved_address_user_ids": approved})
