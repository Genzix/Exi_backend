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


class ChatTextRetiredView(APIView):
    """
    POST /api/exi-ai/promises/detect/
    POST /api/exi-ai/promises/check-completion/
    POST /api/exi-ai/promises/confirm/
    Gone: the first two took the words of a chat, the last kept the task and
    the person's name readable on the server. Promises are found on the phone
    (lib/utils/promise_detector.dart in the app); what may sync is encrypted
    there first (POST /api/assist/items/). The request body is not read.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        return Response(
            {"detail": "EXI reads chats on your phone only. Update the app."},
            status=status.HTTP_410_GONE,
        )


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


class ChatAIPermissionsView(APIView):
    """
    GET / PATCH /api/exi-ai/chats/<str:chat_id>/permissions/
    Per-chat AI permission controls.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        prefs = _get_prefs(request.user.id)
        chat_perms = (prefs.get("chat_permissions") or {}).get(str(chat_id), {"ai_enabled": True})
        return Response({"chat_id": str(chat_id), **chat_perms})

    def patch(self, request, chat_id):
        prefs = _get_prefs(request.user.id)
        all_perms = prefs.setdefault("chat_permissions", {})
        entry = all_perms.get(str(chat_id), {"ai_enabled": True})
        if "ai_enabled" in request.data:
            entry["ai_enabled"] = bool(request.data.get("ai_enabled"))
        all_perms[str(chat_id)] = entry
        _save_prefs(request.user.id, prefs)
        return Response({"chat_id": str(chat_id), **entry})


class ExiSyncView(APIView):
    """
    POST /api/exi-ai/sync/
    Encrypted cross-device commitment synchronization.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        prefs = _get_prefs(request.user.id)
        blobs = request.data.get("encrypted_commitments") or []
        if not isinstance(blobs, list):
            return Response({"detail": "encrypted_commitments must be a list."}, status=status.HTTP_400_BAD_REQUEST)
        existing = prefs.setdefault("encrypted_sync_blobs", [])
        by_id = {b.get("id"): b for b in existing if isinstance(b, dict) and b.get("id")}
        for b in blobs:
            if isinstance(b, dict) and b.get("id"):
                by_id[b["id"]] = b
        prefs["encrypted_sync_blobs"] = list(by_id.values())[:500]
        _save_prefs(request.user.id, prefs)
        return Response({"synced_count": len(prefs["encrypted_sync_blobs"]), "encrypted_commitments": prefs["encrypted_sync_blobs"]})


class ExiDataDeleteView(APIView):
    """
    DELETE /api/exi-ai/data/
    Wipe all EXI AI data and withdraw consent (DPDP compliance).
    """
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request):
        _save_prefs(request.user.id, {
            "controls": {
                "promise_keeper_enabled": False,
                "on_device_only": True,
                "push_notifications_enabled": False,
                "auto_complete_enabled": False,
                "never_suggest_patterns": [],
            },
            "commitments": [],
            "chat_permissions": {},
            "encrypted_sync_blobs": [],
            "relationship_contacts": [],
            "silent_helper_events": [],
        })
        return Response({"deleted": True, "detail": "All EXI AI data deleted and consent withdrawn."})


class RelationshipContactsView(APIView):
    """
    GET / POST /api/exi-ai/relationships/contacts/
    Manage family/favorite contacts, labels (Mom, Dad, etc.), and custom calling intervals.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        return Response({"contacts": prefs.get("relationship_contacts") or []})

    def post(self, request):
        user_id = request.data.get("user_id")
        label = (request.data.get("label") or "").strip()
        if not user_id or not label:
            return Response({"detail": "user_id and label are required."}, status=status.HTTP_400_BAD_REQUEST)
        interval_days = int(request.data.get("interval_days") or 3)
        prefs = _get_prefs(request.user.id)
        rel_contacts = prefs.setdefault("relationship_contacts", [])
        entry = {
            "user_id": int(user_id),
            "label": label,
            "interval_days": max(1, interval_days),
            "last_confirmed_call_at": request.data.get("last_confirmed_call_at"),
        }
        rel_contacts = [c for c in rel_contacts if c.get("user_id") != int(user_id)]
        rel_contacts.append(entry)
        prefs["relationship_contacts"] = rel_contacts
        _save_prefs(request.user.id, prefs)
        return Response({"saved": True, "contact": entry}, status=status.HTTP_201_CREATED)


class RelationshipInsightsView(APIView):
    """
    GET /api/exi-ai/relationships/insights/
    Detect consecutive missed EXI calls and communication gaps for chosen contacts.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from chats.models import Call
        prefs = _get_prefs(request.user.id)
        rel_contacts = prefs.get("relationship_contacts") or []
        now = timezone.now()
        insights = []

        for rc in rel_contacts:
            target_id = rc.get("user_id")
            label = rc.get("label") or "Contact"
            interval_days = int(rc.get("interval_days") or 3)

            recent_calls = list(
                Call.objects.filter(
                    caller_id__in=[request.user.id, target_id],
                    callee_id__in=[request.user.id, target_id],
                ).order_by("-started_at")[:5]
            )
            missed_streak = 0
            for c in recent_calls:
                if c.caller_id == target_id and c.status in ("missed", "rejected", "no_answer"):
                    missed_streak += 1
                else:
                    break
            if missed_streak >= 2:
                insights.append({
                    "type": "missed_call_streak",
                    "user_id": target_id,
                    "label": label,
                    "message": f"{missed_streak} missed EXI calls from {label}. Call back?",
                    "actions": ["call_now", "dismiss"],
                })
                continue

            last_call_at = recent_calls[0].started_at if recent_calls else None
            last_confirmed = _parse_iso(rc.get("last_confirmed_call_at"))
            latest = max([d for d in (last_call_at, last_confirmed) if d is not None], default=None)
            if latest is None or (now - latest) >= timedelta(days=interval_days):
                days_gap = (now - latest).days if latest else interval_days
                insights.append({
                    "type": "communication_gap",
                    "user_id": target_id,
                    "label": label,
                    "message": f"No EXI call with {label} in {days_gap} days. Called another way?",
                    "actions": ["yes_called", "snooze", "dismiss"],
                })

        return Response({"count": len(insights), "insights": insights})


class RelationshipCheckInView(APIView):
    """
    POST /api/exi-ai/relationships/check-in/
    Confirm an external call ('Yes, called') to reset the gap timer.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user_id = request.data.get("user_id")
        if not user_id:
            return Response({"detail": "user_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        prefs = _get_prefs(request.user.id)
        now_iso = timezone.now().isoformat()
        for rc in prefs.get("relationship_contacts") or []:
            if rc.get("user_id") == int(user_id):
                rc["last_confirmed_call_at"] = now_iso
                _save_prefs(request.user.id, prefs)
                return Response({"ok": True, "contact": rc})
        return Response({"detail": "Relationship contact not found."}, status=status.HTTP_404_NOT_FOUND)


class SilentHelperView(APIView):
    """
    GET /api/exi-ai/silent-helper/
    POST /api/exi-ai/silent-helper/events/
    Track user-approved deadlines: insurance, passport, medicine, bills, appointments, travel, warranties.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        events = [e for e in (prefs.get("silent_helper_events") or []) if e.get("status", "active") == "active"]
        return Response({"count": len(events), "events": events})

    def post(self, request):
        import uuid
        title = (request.data.get("title") or "").strip()
        category = (request.data.get("category") or "general").strip().lower()
        due_at = request.data.get("due_at")
        if not title or not due_at:
            return Response({"detail": "title and due_at are required."}, status=status.HTTP_400_BAD_REQUEST)
        prefs = _get_prefs(request.user.id)
        events = prefs.setdefault("silent_helper_events", [])
        record = {
            "id": f"sh-{uuid.uuid4().hex[:10]}",
            "title": title,
            "category": category,
            "due_at": due_at,
            "status": "active",
            "created_at": timezone.now().isoformat(),
        }
        events.insert(0, record)
        prefs["silent_helper_events"] = events[:200]
        _save_prefs(request.user.id, prefs)
        return Response({"saved": True, "event": record}, status=status.HTTP_201_CREATED)


class ComingUpView(APIView):
    """
    GET /api/exi-ai/coming-up/
    All active commitments & Silent Helper events due in the next 30 days.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        now = timezone.now()
        cutoff = now + timedelta(days=30)
        items = []
        for c in prefs.get("commitments") or []:
            if c.get("status") in ("active", "snoozed"):
                dt = _parse_iso(c.get("due_at"))
                if dt and now <= dt <= cutoff:
                    items.append({"source": "promise_keeper", **c})
        for e in prefs.get("silent_helper_events") or []:
            if e.get("status", "active") == "active":
                dt = _parse_iso(e.get("due_at"))
                if dt and now <= dt <= cutoff:
                    items.append({"source": "silent_helper", **e})
        return Response({"count": len(items), "items": items})


class DailyDigestView(APIView):
    """
    GET /api/exi-ai/daily-digest/
    One morning summary card of low-priority/upcoming items.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        active = [c for c in (prefs.get("commitments") or []) if c.get("status") == "active"]
        sh = [e for e in (prefs.get("silent_helper_events") or []) if e.get("status", "active") == "active"]
        return Response({
            "title": "Your EXI Daily Digest",
            "promises_count": len(active),
            "silent_helper_count": len(sh),
            "items": (active[:5] + sh[:5]),
        })


class WaitingOnView(APIView):
    """
    GET /api/exi-ai/waiting-on/
    Promises others made to the user.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        items = [c for c in (prefs.get("commitments") or []) if c.get("direction") == "incoming" and c.get("status") == "active"]
        return Response({"count": len(items), "items": items})


class MeetingBriefView(APIView):
    """
    GET /api/exi-ai/meeting-brief/
    Upcoming meeting & appointment brief from confirmed items.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        meetings = [
            e for e in (prefs.get("silent_helper_events") or [])
            if e.get("status", "active") == "active" and e.get("category") in ("appointment", "meeting", "work")
        ]
        return Response({"count": len(meetings), "briefs": meetings[:10]})


# ===========================================================================
# Phase 2: Life Areas & Inside-Chat Assistants
# ===========================================================================

def _add_phase2_item(user_id, bucket, payload):
    import uuid
    prefs = _get_prefs(user_id)
    phase2 = prefs.setdefault("phase2", {})
    items = phase2.setdefault(bucket, [])
    now_iso = timezone.now().isoformat()
    record = {
        "id": f"p2-{uuid.uuid4().hex[:10]}",
        "bucket": bucket,
        "status": "active",
        "created_at": now_iso,
        **payload,
    }
    items.insert(0, record)
    phase2[bucket] = items[:200]
    if payload.get("due_at"):
        sh = prefs.setdefault("silent_helper_events", [])
        sh.insert(0, {
            "id": record["id"],
            "title": payload.get("title") or payload.get("name") or bucket,
            "category": bucket,
            "due_at": payload["due_at"],
            "status": "active",
            "created_at": now_iso,
        })
        prefs["silent_helper_events"] = sh[:200]
    _save_prefs(user_id, prefs)
    return record


class Phase2HealthView(APIView):
    """GET / POST /api/exi-ai/phase2/health/"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        items = (prefs.get("phase2") or {}).get("health") or []
        return Response({"count": len(items), "items": items})

    def post(self, request):
        title = (request.data.get("title") or request.data.get("medicine_name") or "").strip()
        if not title:
            return Response({"detail": "title is required."}, status=status.HTTP_400_BAD_REQUEST)
        rec = _add_phase2_item(request.user.id, "health", {
            "title": title,
            "kind": (request.data.get("kind") or "medicine_refill").strip(),
            "due_at": request.data.get("due_at"),
            "notes": (request.data.get("notes") or "").strip(),
        })
        return Response({"saved": True, "item": rec}, status=status.HTTP_201_CREATED)


class Phase2SmartVaultView(APIView):
    """GET / POST /api/exi-ai/phase2/vault/"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        items = (prefs.get("phase2") or {}).get("vault") or []
        return Response({"count": len(items), "items": items})

    def post(self, request):
        title = (request.data.get("title") or "").strip()
        if not title:
            return Response({"detail": "title is required."}, status=status.HTTP_400_BAD_REQUEST)
        rec = _add_phase2_item(request.user.id, "vault", {
            "title": title,
            "kind": (request.data.get("kind") or "warranty").strip(),
            "due_at": request.data.get("due_at"),
            "document_ref": request.data.get("document_ref"),
        })
        return Response({"saved": True, "item": rec}, status=status.HTTP_201_CREATED)


class Phase2MoneyDocsView(APIView):
    """GET / POST /api/exi-ai/phase2/money-docs/"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        items = (prefs.get("phase2") or {}).get("money_docs") or []
        return Response({"count": len(items), "items": items})

    def post(self, request):
        title = (request.data.get("title") or "").strip()
        if not title:
            return Response({"detail": "title is required."}, status=status.HTTP_400_BAD_REQUEST)
        rec = _add_phase2_item(request.user.id, "money_docs", {
            "title": title,
            "kind": (request.data.get("kind") or "bill").strip(),
            "amount": request.data.get("amount"),
            "due_at": request.data.get("due_at"),
        })
        return Response({"saved": True, "item": rec}, status=status.HTTP_201_CREATED)


class Phase2WorkCalendarView(APIView):
    """GET / POST /api/exi-ai/phase2/work-calendar/"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        items = (prefs.get("phase2") or {}).get("work_calendar") or []
        return Response({"count": len(items), "items": items})

    def post(self, request):
        title = (request.data.get("title") or "").strip()
        if not title:
            return Response({"detail": "title is required."}, status=status.HTTP_400_BAD_REQUEST)
        rec = _add_phase2_item(request.user.id, "work_calendar", {
            "title": title,
            "kind": (request.data.get("kind") or "follow_up").strip(),
            "due_at": request.data.get("due_at"),
            "calendar_synced": bool(request.data.get("calendar_synced", False)),
        })
        return Response({"saved": True, "item": rec}, status=status.HTTP_201_CREATED)


class Phase2CelebrationsView(APIView):
    """GET / POST /api/exi-ai/phase2/celebrations/ (Gift Assistant + Celebration Planner)"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        items = (prefs.get("phase2") or {}).get("celebrations") or []
        return Response({"count": len(items), "items": items})

    def post(self, request):
        title = (request.data.get("title") or request.data.get("occasion") or "").strip()
        if not title:
            return Response({"detail": "title or occasion is required."}, status=status.HTTP_400_BAD_REQUEST)
        rec = _add_phase2_item(request.user.id, "celebrations", {
            "title": title,
            "person": (request.data.get("person") or "").strip() or None,
            "gift_ideas": list(request.data.get("gift_ideas") or []),
            "budget": request.data.get("budget"),
            "due_at": request.data.get("due_at"),
        })
        return Response({"saved": True, "item": rec}, status=status.HTTP_201_CREATED)


class Phase2KnowledgeCardsView(APIView):
    """POST /api/exi-ai/phase2/knowledge-cards/"""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        topic = (request.data.get("topic") or "").strip().lower()
        cards = {
            "passport": {"title": "Passport Renewal", "summary": "Check validity (6+ months required for most international travel).", "source": "Official Travel Guidelines"},
            "visa": {"title": "Visa Information", "summary": "Verify entry requirements and processing timelines before booking.", "source": "Official Immigration Portal"},
            "insurance": {"title": "Insurance Policy", "summary": "Keep policy number and renewal date in Smart Vault for quick claims.", "source": "EXI Smart Vault"},
            "medicine": {"title": "Medicine Information", "summary": "General information only; always follow your doctor's prescribed dosage.", "source": "General Health Reference"},
            "government": {"title": "Government Services", "summary": "Keep DigiLocker / official IDs up to date before appointments.", "source": "Official Citizen Services"},
        }
        card = cards.get(topic)
        if not card:
            return Response({"found": False})
        return Response({"found": True, "card": card})


# ===========================================================================
# Phase 3: Family Space, Caregiver Mode, Family Safety, Coach, ABHA & Weekly
# ===========================================================================

class Phase3FamilySpaceView(APIView):
    """GET / POST /api/exi-ai/phase3/family-space/ (Shared calendar, lists, tasks, shared promises)"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        items = (prefs.get("phase3") or {}).get("family_space") or []
        return Response({"count": len(items), "items": items})

    def post(self, request):
        import uuid
        title = (request.data.get("title") or "").strip()
        if not title:
            return Response({"detail": "title is required."}, status=status.HTTP_400_BAD_REQUEST)
        prefs = _get_prefs(request.user.id)
        p3 = prefs.setdefault("phase3", {})
        items = p3.setdefault("family_space", [])
        rec = {
            "id": f"fam-{uuid.uuid4().hex[:10]}",
            "title": title,
            "kind": (request.data.get("kind") or "shared_promise").strip(),
            "member_ids": list(request.data.get("member_ids") or []),
            "due_at": request.data.get("due_at"),
            "status": "active",
            "created_at": timezone.now().isoformat(),
        }
        items.insert(0, rec)
        p3["family_space"] = items[:200]
        _save_prefs(request.user.id, prefs)
        return Response({"saved": True, "item": rec}, status=status.HTTP_201_CREATED)


class Phase3FamilySafetyView(APIView):
    """GET / POST /api/exi-ai/phase3/family-safety/ (Caregiver Mode + Two-sided Family Safety consent)"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        safety = (prefs.get("phase3") or {}).get("family_safety") or {"caregiver_mode": False, "consented_members": []}
        return Response(safety)

    def post(self, request):
        prefs = _get_prefs(request.user.id)
        p3 = prefs.setdefault("phase3", {})
        safety = p3.setdefault("family_safety", {"caregiver_mode": False, "consented_members": []})
        if "caregiver_mode" in request.data:
            safety["caregiver_mode"] = bool(request.data.get("caregiver_mode"))
        if request.data.get("member_id"):
            mid = int(request.data["member_id"])
            consent = bool(request.data.get("consent", True))
            members = [m for m in safety.get("consented_members", []) if m.get("user_id") != mid]
            if consent:
                members.append({"user_id": mid, "two_sided_consent": True, "updated_at": timezone.now().isoformat()})
            safety["consented_members"] = members
        _save_prefs(request.user.id, prefs)
        return Response(safety)


class Phase3ConversationCoachView(APIView):
    """POST /api/exi-ai/phase3/conversation-coach/"""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        text = (request.data.get("text") or "").strip()
        if not text:
            return Response({"detail": "text is required."}, status=status.HTTP_400_BAD_REQUEST)
        harsh_markers = ("always", "never", "stupid", "useless", "annoying", "hate", "why can't you")
        needs_coaching = any(w in text.lower() for w in harsh_markers)
        suggestion = (
            "I wanted to share how I'm feeling about this—could we talk through it when you have a moment?"
            if needs_coaching
            else text
        )
        return Response({
            "needs_coaching": needs_coaching,
            "original_text": text,
            "suggested_text": suggestion,
        })


class Phase3AbhaView(APIView):
    """GET / POST /api/exi-ai/phase3/abha/ (ABHA ID & consented health/lab records)"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        abha = (prefs.get("phase3") or {}).get("abha") or {"linked": False, "abha_id": None, "records": []}
        return Response(abha)

    def post(self, request):
        prefs = _get_prefs(request.user.id)
        p3 = prefs.setdefault("phase3", {})
        abha = p3.setdefault("abha", {"linked": False, "abha_id": None, "records": []})
        if request.data.get("abha_id"):
            abha["abha_id"] = str(request.data["abha_id"]).strip()
            abha["linked"] = True
        if request.data.get("record_title"):
            abha.setdefault("records", []).insert(0, {
                "title": str(request.data["record_title"]).strip(),
                "added_at": timezone.now().isoformat(),
            })
        _save_prefs(request.user.id, prefs)
        return Response(abha)


class Phase3WeeklySummaryView(APIView):
    """GET /api/exi-ai/phase3/weekly-summary/"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = _get_prefs(request.user.id)
        commitments = prefs.get("commitments") or []
        done_count = sum(1 for c in commitments if c.get("status") == "done")
        active_count = sum(1 for c in commitments if c.get("status") in ("active", "snoozed"))
        family_count = len((prefs.get("phase3") or {}).get("family_space") or [])
        return Response({
            "title": "Your EXI Weekly Summary",
            "completed_promises": done_count,
            "active_promises": active_count,
            "family_items": family_count,
        })
