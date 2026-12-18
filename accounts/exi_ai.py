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


def _detect_language(text):
    lower = text.lower()
    hindi_markers = ("kal", "aaj", "raat", "bhej", "karunga", "karungi", "dunga", "dungi", "paise", "baat")
    telugu_markers = ("repu", "ee roju", "pampistanu", "chestanu", "istanu", "dabbulu", "matladutanu")
    has_hi = any(re.search(rf"\b{m}\b", lower) for m in hindi_markers)
    has_te = any(re.search(rf"\b{m}\b", lower) for m in telugu_markers)
    has_en = bool(re.search(r"\b(i'll|i will|call|send|pay|tomorrow|tonight|friday|monday)\b", lower))
    if (has_hi or has_te) and has_en:
        return "mixed"
    if has_hi:
        return "hi"
    if has_te:
        return "te"
    return "en"


def _extract_due_datetime(text, now=None):
    now = now or timezone.now()
    lower = text.lower()
    due = now
    date_label = "today"
    time_label = None

    if any(w in lower for w in ("tomorrow", "kal", "repu")):
        due = now + timedelta(days=1)
        date_label = due.strftime("%Y-%m-%d")
        due = due.replace(hour=10, minute=0, second=0, microsecond=0)
        time_label = "10:00"
    elif any(w in lower for w in ("tonight", "aaj raat", "ee roju raatri")):
        date_label = now.strftime("%Y-%m-%d")
        due = now.replace(hour=20, minute=0, second=0, microsecond=0)
        if due <= now:
            due = due + timedelta(hours=1)
        time_label = "20:00"
    else:
        weekdays = {
            "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6,
        }
        matched_day = None
        for name, idx in weekdays.items():
            if re.search(rf"\b{name}\b", lower):
                days_ahead = (idx - now.weekday()) % 7
                if days_ahead == 0:
                    days_ahead = 7
                due = (now + timedelta(days=days_ahead)).replace(hour=10, minute=0, second=0, microsecond=0)
                date_label = due.strftime("%Y-%m-%d")
                time_label = "10:00"
                matched_day = name
                break
        if not matched_day:
            due = (now + timedelta(hours=2)).replace(second=0, microsecond=0)
            date_label = due.strftime("%Y-%m-%d")
            time_label = due.strftime("%H:%M")

    return due, date_label, time_label


def detect_promise_from_text(text, person_hint=None):
    """
    Phase 0 Promise Keeper detector for English, Hindi, Telugu, and mixed-language chats.
    Returns None if no promise is detected.
    """
    if not text or not isinstance(text, str):
        return None
    cleaned = text.strip()
    lower = cleaned.lower()

    promise_patterns = [
        r"\b(i'll|i will|i am going to|gonna)\b",
        r"\b(kal|aaj\s+raat|bhej\s+dunga|bhej\s+dungi|call\s+karunga|call\s+karungi|de\s+dunga|de\s+dungi)\b",
        r"\b(repu|pampistanu|chestanu|istanu|matladutanu)\b",
    ]
    if not any(re.search(p, lower) for p in promise_patterns):
        return None

    # Extract person
    person = person_hint
    if not person:
        m_person = re.search(r"\b(?:call|pay|send(?:\s+the)?\s+\w+\s+to|text|message|meet)\s+([A-Z][a-zA-Z]+|Mom|Dad|Bhai|Anna)\b", cleaned)
        if m_person:
            person = m_person.group(1)

    # Extract task
    task = cleaned
    task = re.sub(r"^(?:i'll|i will|i am going to)\s+", "", task, flags=re.IGNORECASE).strip().rstrip(".")
    if not task:
        task = cleaned

    due_dt, date_label, time_label = _extract_due_datetime(cleaned)
    lang = _detect_language(cleaned)

    return {
        "task": task,
        "person": person,
        "date": date_label,
        "time": time_label,
        "due_at": due_dt.isoformat(),
        "language": lang,
        "confidence": 0.88,
        "why_noticed": f"Detected a commitment in {lang} chat message.",
        "original_message": cleaned,
    }


def detect_completion_from_text(text):
    if not text or not isinstance(text, str):
        return False
    lower = text.lower()
    completion_markers = (
        r"\b(sent|called|paid|done|completed|finished|shared)\b",
        r"\b(bhej\s+diya|call\s+kar\s+diya|de\s+diya|ho\s+gaya)\b",
        r"\b(pampinchanu|chesanu|ichanu|ayipoyindi)\b",
    )
    return any(re.search(p, lower) for p in completion_markers)


def _dedupe_key(task, person):
    norm_task = re.sub(r"\s+", " ", (task or "").strip().lower())
    norm_person = (person or "").strip().lower()
    return f"{norm_task}::{norm_person}"


class PromiseDetectView(APIView):
    """
    POST /api/exi-ai/promises/detect/
    Step 1 & 2: Detect a promise from chat text (or accept on-device extracted fields)
    and return the "Should I remind you?" confirmation card without saving yet.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        prefs = _get_prefs(request.user.id)
        controls = prefs["controls"]
        if not controls.get("promise_keeper_enabled", True):
            return Response({"detected": False, "reason": "Promise Keeper is disabled."})

        text = (request.data.get("text") or request.data.get("message") or "").strip()
        person_hint = (request.data.get("person") or "").strip() or None
        extracted = detect_promise_from_text(text, person_hint=person_hint)
        if not extracted:
            return Response({"detected": False})

        # Check never_suggest suppression
        dkey = _dedupe_key(extracted["task"], extracted["person"])
        if dkey in (controls.get("never_suggest_patterns") or []):
            return Response({"detected": False, "suppressed": True})

        return Response({
            "detected": True,
            "card": {
                "title": "Should I remind you?",
                "summary": extracted["task"],
                "actions": [
                    {"id": "confirm", "label": "Yes, remind me"},
                    {"id": "decline", "label": "No, thanks"},
                ],
            },
            "proposal": extracted,
        })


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
        original_message = request.data.get("encrypted_payload") or request.data.get("original_message") or ""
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
            "original_message": original_message,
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


class PromiseAutoCompleteView(APIView):
    """
    POST /api/exi-ai/promises/check-completion/
    Step 4: Automatically complete matching active commitment when clearly confirmed.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        text = (request.data.get("text") or "").strip()
        if not detect_completion_from_text(text):
            return Response({"completed": False})

        prefs = _get_prefs(request.user.id)
        if not prefs["controls"].get("auto_complete_enabled", True):
            return Response({"completed": False, "reason": "Auto-complete disabled."})

        lower = text.lower()
        completed_ids = []
        now_iso = timezone.now().isoformat()
        for c in prefs["commitments"]:
            if c.get("status") not in ("active", "snoozed"):
                continue
            person = (c.get("person") or "").lower()
            task_words = [w for w in re.findall(r"[a-zA-Z]+", (c.get("task") or "").lower()) if len(w) > 3]
            if (person and person in lower) or any(w in lower for w in task_words):
                c["status"] = "done"
                c["completed_at"] = now_iso
                c["auto_completed"] = True
                completed_ids.append(c["id"])

        if completed_ids:
            _save_prefs(request.user.id, prefs)
        return Response({"completed": bool(completed_ids), "completed_ids": completed_ids})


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
