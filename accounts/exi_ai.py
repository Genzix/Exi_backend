import re
import uuid
from datetime import datetime, timedelta
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView


def _get_prefs(user_id):
    from .views import get_section_preferences
    data = get_section_preferences(user_id, "exi_ai") or {}
    data.setdefault("controls", {
        "promise_keeper_enabled": True,
        "on_device_only": True,
        "push_notifications_enabled": True,
        "auto_complete_enabled": True,
        "never_suggest_patterns": [],
    })
    data.setdefault("commitments", [])
    return data


def _save_prefs(user_id, data):
    from .views import update_section_preferences
    update_section_preferences(user_id, "exi_ai", data)


def _parse_iso(val):
    if not val:
        return None
    dt = parse_datetime(str(val))
    if dt is not None and timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _dedupe_key(task, person):
    norm_task = re.sub(r"\s+", " ", (task or "").strip().lower())
    norm_person = (person or "").strip().lower()
    return f"{norm_task}::{norm_person}"


class ChatTextRetiredView(APIView):
    """
    POST /api/exi-ai/promises/detect/
    POST /api/exi-ai/promises/check-completion/
    Gone: these took the words of a chat. Promises are found on the phone
    (lib/utils/promise_detector.dart in the app) and chat text for EXI's AI
    features never comes to the server. The request body is not read.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        return Response(
            {"detail": "EXI reads chats on your phone only. Update the app."},
            status=status.HTTP_410_GONE,
        )


class PromiseConfirmView(APIView):
    """
    POST /api/exi-ai/promises/confirm/
    Step 2 & 4: Save ONLY confirmed commitments; handle duplicate detection & deadline updates.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        confirm = bool(request.data.get("confirm", False))
        if not confirm:
            return Response({"saved": False, "detail": "Commitment declined."})

        task = (request.data.get("task") or "").strip()
        if not task:
            return Response({"detail": "task is required."}, status=status.HTTP_400_BAD_REQUEST)

        person = (request.data.get("person") or "").strip() or None
        due_at = request.data.get("due_at")
        why_noticed = (request.data.get("why_noticed") or "Confirmed from EXI chat.").strip()
        conversation_id = request.data.get("conversation_id")

        prefs = _get_prefs(request.user.id)
        commitments = prefs["commitments"]
        dkey = _dedupe_key(task, person)
        now_iso = timezone.now().isoformat()

        # Duplicate detection: update deadline if an active commitment with same task+person exists
        for item in commitments:
            if item.get("status") in ("active", "snoozed") and item.get("dedupe_key") == dkey:
                if due_at:
                    item["due_at"] = due_at
                item["updated_at"] = now_iso
                item["why_noticed"] = why_noticed
                _save_prefs(request.user.id, prefs)
                return Response({"saved": True, "updated_existing": True, "commitment": item})

        record = {
            "id": f"prm-{uuid.uuid4().hex[:10]}",
            "dedupe_key": dkey,
            "task": task,
            "person": person,
            "due_at": due_at or (timezone.now() + timedelta(hours=2)).isoformat(),
            "why_noticed": why_noticed,
            "conversation_id": str(conversation_id) if conversation_id else None,
            "status": "active",
            "notified": False,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        commitments.insert(0, record)
        prefs["commitments"] = commitments[:200]
        _save_prefs(request.user.id, prefs)
        return Response({"saved": True, "updated_existing": False, "commitment": record}, status=status.HTTP_201_CREATED)


class INoticedListView(APIView):
    """
    GET /api/exi-ai/noticed/
    Step 3 & 5: Central 'I Noticed' screen.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        now = timezone.now()
        items = []
        for c in prefs["commitments"]:
            st = c.get("status")
            if st == "snoozed":
                snooze_until = _parse_iso(c.get("snooze_until"))
                if snooze_until and snooze_until > now:
                    continue
            if st in ("active", "snoozed"):
                items.append({
                    **c,
                    "what_needs_attention": c.get("task"),
                    "available_actions": ["done", "snooze", "dismiss", "never_suggest"],
                })
        return Response({"count": len(items), "items": items})


class INoticedActionView(APIView):
    """
    POST /api/exi-ai/noticed/<str:item_id>/action/
    Step 3: Done, Snooze, Dismiss, Never suggest this.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, item_id):
        action = (request.data.get("action") or "").strip().lower()
        if action not in ("done", "snooze", "dismiss", "never_suggest"):
            return Response({"detail": "Invalid action."}, status=status.HTTP_400_BAD_REQUEST)

        prefs = _get_prefs(request.user.id)
        target = None
        for c in prefs["commitments"]:
            if c.get("id") == item_id:
                target = c
                break
        if not target:
            return Response({"detail": "Item not found."}, status=status.HTTP_404_NOT_FOUND)

        now = timezone.now()
        if action == "done":
            target["status"] = "done"
            target["completed_at"] = now.isoformat()
        elif action == "dismiss":
            target["status"] = "dismissed"
        elif action == "snooze":
            mins = int(request.data.get("snooze_minutes") or 60)
            target["status"] = "snoozed"
            target["snooze_until"] = (now + timedelta(minutes=mins)).isoformat()
            target["due_at"] = target["snooze_until"]
        elif action == "never_suggest":
            target["status"] = "dismissed"
            patterns = prefs["controls"].setdefault("never_suggest_patterns", [])
            if target.get("dedupe_key") and target["dedupe_key"] not in patterns:
                patterns.append(target["dedupe_key"])

        target["updated_at"] = now.isoformat()
        _save_prefs(request.user.id, prefs)
        return Response({"ok": True, "item": target})


class ExiTodayView(APIView):
    """
    GET /api/exi-ai/today/
    Step 5: 'Today' screen — active commitments due today or overdue.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        now = timezone.now()
        end_of_today = now.replace(hour=23, minute=59, second=59, microsecond=999999)
        today_items = []
        for c in prefs["commitments"]:
            if c.get("status") not in ("active", "snoozed"):
                continue
            due_dt = _parse_iso(c.get("due_at"))
            if due_dt and due_dt <= end_of_today:
                today_items.append(c)
        return Response({"count": len(today_items), "items": today_items})


class ExiControlsView(APIView):
    """
    GET / PATCH /api/exi-ai/controls/
    Step 5: 'EXI Controls' screen.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        return Response({"controls": prefs["controls"]})

    def patch(self, request):
        prefs = _get_prefs(request.user.id)
        controls = prefs["controls"]
        for key in ("promise_keeper_enabled", "on_device_only", "push_notifications_enabled", "auto_complete_enabled"):
            if key in request.data:
                controls[key] = bool(request.data.get(key))
        if "never_suggest_patterns" in request.data and isinstance(request.data["never_suggest_patterns"], list):
            controls["never_suggest_patterns"] = request.data["never_suggest_patterns"]
        _save_prefs(request.user.id, prefs)
        return Response({"controls": controls})


class ReminderDispatchView(APIView):
    """
    POST /api/exi-ai/reminders/dispatch/
    Step 4: Dispatch due reminder notifications.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        prefs = _get_prefs(request.user.id)
        if not prefs["controls"].get("push_notifications_enabled", True):
            return Response({"dispatched": 0, "reason": "Push notifications disabled."})

        now = timezone.now()
        dispatched = []
        for c in prefs["commitments"]:
            if c.get("status") != "active" or c.get("notified"):
                continue
            due_dt = _parse_iso(c.get("due_at"))
            if due_dt and due_dt <= now:
                c["notified"] = True
                c["notified_at"] = now.isoformat()
                dispatched.append(c["id"])

        if dispatched:
            _save_prefs(request.user.id, prefs)
        return Response({"dispatched": len(dispatched), "commitment_ids": dispatched})
