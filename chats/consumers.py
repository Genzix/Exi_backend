import asyncio
import json
import logging

from asgiref.sync import sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone
from django.db import models

from .utils import broadcast_call_signal

call_log = logging.getLogger('chats.calls')

# Dropped `ws/calls/` sockets still within their grace period.
_drop_watches = set()


class _DeviceSessionMixin:
    """Close (4001) a socket once its device is logged out. Sockets of the
    person's other devices stay open (accounts/sessions.py)."""

    async def _join_session_group(self):
        user = self.scope.get("user")
        if user and not user.is_anonymous:
            self.session_group_name = f"user_session_{user.id}"
            await self.channel_layer.group_add(self.session_group_name, self.channel_name)

    async def _leave_session_group(self):
        if hasattr(self, "session_group_name"):
            await self.channel_layer.group_discard(self.session_group_name, self.channel_name)

    async def session_revoked(self, event):
        sid = (self.scope.get("login_session") or {}).get("sid")
        if sid and sid == event.get("keep_sid"):
            return
        if not await self._session_is_live():
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "session_revoked",
                        "detail": "This device was logged out.",
                    },
                    cls=DjangoJSONEncoder,
                )
            )
            await self.close(code=4001)

    @sync_to_async
    def _session_is_live(self):
        from django.contrib.auth import get_user_model

        from accounts.sessions import session_is_live

        user = get_user_model().objects.filter(id=self.scope["user"].id, is_active=True).first()
        return user is not None and session_is_live(user, self.scope.get("login_session") or {})


class ChatConsumer(_DeviceSessionMixin, AsyncWebsocketConsumer):
    async def connect(self):
        self.conversation_id = self.scope["url_route"]["kwargs"]["chat_id"]
        self.room_group_name = f"chat_{self.conversation_id}"
        user = self.scope["user"]

        if user.is_anonymous:
            await self.close()
            return

        is_participant = await self._is_participant(user.id, self.conversation_id)
        if not is_participant:
            await self.close()
            return

        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self._join_session_group()
        await self.accept()

        # A device with a session says itself when it enters or leaves the
        # foreground; a room socket can also reconnect in the background.
        if not (self.scope.get("login_session") or {}).get("sid"):
            from accounts.presence import mark_online

            await sync_to_async(mark_online)(user.id)
        # The other person as they are now: the screen may have opened from
        # an inbox loaded a while ago. Changes follow on `ws/calls/`.
        presence = await self._partner_presence(user)
        if presence:
            await self.send(
                text_data=json.dumps(
                    {"type": "presence_update", **presence}, cls=DjangoJSONEncoder
                )
            )

    async def disconnect(self, close_code):
        user = self.scope.get("user")
        if user and not user.is_anonymous:
            # Leaving a room says nothing about presence: they may still be
            # in the app (accounts/presence.py).
            # Gone mid-sentence (app killed, signal lost, chat closed): the
            # others stop seeing "typing…" now, not when the TTL runs out.
            from .utils import clear_typing_status

            await sync_to_async(clear_typing_status)(self.conversation_id, user.id)
            await self.channel_layer.group_discard(
                self.room_group_name, self.channel_name
            )
        await self._leave_session_group()

    async def receive(self, text_data=None, bytes_data=None):
        try:
            data = json.loads(text_data or "")
        except (TypeError, ValueError):
            await self._send_error("Frames must be JSON objects.")
            return
        if not isinstance(data, dict):
            await self._send_error("Frames must be JSON objects.")
            return
        action = data.get("action")
        # Echoed back on the resulting chat_message so the sender can match
        # its optimistic bubble to the saved message.
        client_id = str(data.get("client_id") or "")[:64]

        if action == "ping":
            await self.send(text_data=json.dumps({"type": "pong"}))
        elif action == "typing":
            # `is_typing` must be a real true to start; anything else stops.
            # `activity`: "typing" (default) or "recording" (a voice note).
            from .utils import set_typing_status

            await sync_to_async(set_typing_status)(
                self.conversation_id,
                self.scope["user"].id,
                data.get("is_typing") is True,
                data.get("activity"),
            )
        elif action == "send_message":
            content = (data.get("content") or "").strip()
            ciphertext = (data.get("ciphertext") or "").strip()
            if not content and not ciphertext:
                await self._send_error("Content or ciphertext is required.")
                return

            allowed, detail = await self._check_send_allowed(
                self.scope["user"].id, self.conversation_id
            )
            if not allowed:
                await self._send_error(detail)
                return

            message_data = await self._create_message(
                self.scope["user"].id,
                self.conversation_id,
                content,
                ciphertext=ciphertext,
                sender_device_id=(data.get("sender_device_id") or "").strip(),
                encryption_version=data.get("encryption_version") or 1,
            )
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    "type": "chat_message",
                    "message": message_data,
                    "client_id": client_id,
                    "sender_channel": self.channel_name,
                },
            )
            # Sent: whatever they were typing has landed.
            from .utils import clear_typing_status

            await sync_to_async(clear_typing_status)(
                self.conversation_id, self.scope["user"].id
            )
        elif action in ("set_permissions", "update_permissions"):
            from .chat_permissions import update_chat_permissions
            perms = await sync_to_async(update_chat_permissions)(
                self.conversation_id, self.scope["user"].id, data
            )
            await self.send(
                text_data=json.dumps({
                    "type": "chat_permissions_updated",
                    "chat_id": str(self.conversation_id),
                    "permissions": perms,
                })
            )
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    "type": "chat_permissions_broadcast",
                    "user_id": self.scope["user"].id,
                    "permissions": perms,
                },
            )
        elif action in ("get_permissions",):
            from .chat_permissions import get_chat_permissions_display
            perms = await sync_to_async(get_chat_permissions_display)(
                self.conversation_id, self.scope["user"].id
            )
            await self.send(
                text_data=json.dumps({
                    "type": "chat_permissions",
                    "chat_id": str(self.conversation_id),
                    "permissions": perms,
                })
            )
        elif action == "mark_delivered":
            message_id = data.get("message_id")
            if message_id:
                result = await self._update_message_status(
                    self.scope["user"].id, message_id, "delivered"
                )
                if result:
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            "type": "message_status",
                            "message_id": str(result["id"]),
                            "status": result["status"],
                        },
                    )
        elif action == "mark_read":
            message_id = data.get("message_id")
            if message_id:
                result = await self._update_message_status(
                    self.scope["user"].id, message_id, "read"
                )
                if result:
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            "type": "message_status",
                            "message_id": str(result["id"]),
                            "status": result["status"],
                        },
                    )
        elif action == "send_attachment":
            att_type = data.get("attachment_type") or data.get("type")
            att_payload = data.get("data") or data.get("payload") or {}
            allowed, detail = await self._check_send_allowed(
                self.scope["user"].id, self.conversation_id
            )
            if not allowed:
                await self._send_error(detail)
                return

            if (att_type or "").lower() in (
                "camera",
                "photos",
                "documents",
                "image",
                "video",
                "document",
                "audio",
                "voice",
            ):
                media_allowed, media_err = await self._check_media_allowed(
                    self.scope["user"].id, self.conversation_id
                )
                if not media_allowed:
                    await self._send_error(media_err)
                    return

            message_data = await self._create_attachment_message(
                self.scope["user"].id,
                self.conversation_id,
                att_type,
                att_payload,
            )
            if message_data:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        "type": "chat_message",
                        "message": message_data,
                        "client_id": client_id,
                        "sender_channel": self.channel_name,
                    },
                )
        elif action == "open_exi_pop":
            msg_id = data.get("message_id")
            if msg_id:
                pop_info = await self._mark_exi_pop_opened(
                    self.scope["user"].id, self.conversation_id, msg_id
                )
                if pop_info:
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            "type": "exi_pop_opened",
                            **pop_info,
                        },
                    )
        elif action == "vote_poll":
            msg_id = data.get("message_id")
            option_ids = data.get("option_ids") or []
            if msg_id and option_ids:
                poll_info = await self._record_poll_vote(
                    self.scope["user"].id, self.conversation_id, msg_id, option_ids
                )
                if poll_info:
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            "type": "poll_updated",
                            **poll_info,
                        },
                    )

    async def chat_message(self, event):
        payload = {"type": "chat_message", "message": event["message"]}
        # Only the sender gets its client_id back: the socket that sent it, or
        # for a REST send (no sending socket) every socket of the sender.
        if event.get("client_id"):
            channel = event.get("sender_channel")
            mine = (
                channel == self.channel_name
                if channel
                else event.get("sender_user_id") == getattr(self.scope.get("user"), "id", None)
            )
            if mine:
                payload["client_id"] = event["client_id"]
        await self.send(text_data=json.dumps(payload, cls=DjangoJSONEncoder))

    async def message_status(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "message_status",
                    "message_id": event["message_id"],
                    "status": event["status"],
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def live_location_update(self, event):
        """Someone's live location moved or ended (chats/live_location.py)."""
        await self.send(
            text_data=json.dumps(
                {"type": "live_location_update", **event["location"]},
                cls=DjangoJSONEncoder,
            )
        )

    async def attachment_update(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "attachment_update",
                    "message_id": event["message_id"],
                    "attachment_available": event["attachment_available"],
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def typing_status(self, event):
        viewer_id = self.scope["user"].id
        if event["user_id"] == viewer_id:
            return
        # Only the people the typer's privacy (and blocks) allow.
        audience = event.get("audience")
        if audience is not None and viewer_id not in audience:
            return
        await self.send(
            text_data=json.dumps(
                {
                    "type": "typing_status",
                    "user_id": event["user_id"],
                    "is_typing": event["is_typing"],
                    "activity": event.get("activity", "typing"),
                    "ttl": event.get("ttl"),
                    "display_name": event.get("display_name", ""),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def chat_permissions_broadcast(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "chat_permissions_updated",
                    "chat_id": str(self.conversation_id),
                    "user_id": event.get("user_id"),
                    "permissions": event.get("permissions"),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def message_pin_updated(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "message_pin_updated",
                    "chat_id": event.get("chat_id"),
                    "message_id": event.get("message_id"),
                    "is_pinned": event.get("is_pinned"),
                    "pinned_by": event.get("pinned_by"),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def reaction_update(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "reaction_update",
                    "message_id": event["message_id"],
                    "user_id": event["user_id"],
                    "reaction": event["reaction"],
                    "action": event["action"],
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def disappearing_timer_updated(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "disappearing_timer_updated",
                    "chat_id": event["chat_id"],
                    "duration": event["duration"],
                    "updated_by": event["updated_by"],
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def exi_pop_opened(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "exi_pop_opened",
                    "message_id": event["message_id"],
                    "opened_by": event["opened_by"],
                    "opened_by_name": event.get("opened_by_name", ""),
                    "pop_type": event.get("pop_type", "confetti"),
                    "effect": event.get("effect", "burst"),
                    "sound": event.get("sound", "pop"),
                    "intensity": event.get("intensity", "classic"),
                    "seed": event.get("seed", 0),
                    "combo": event.get("combo", 1),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def poll_updated(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "poll_updated",
                    "message_id": event.get("message_id"),
                    "chat_id": event.get("chat_id"),
                    "poll": event.get("poll"),
                    "voted_by": event.get("voted_by"),
                    "voted_by_name": event.get("voted_by_name", ""),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def poll_closed(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "poll_closed",
                    "message_id": event.get("message_id"),
                    "chat_id": event.get("chat_id"),
                    "closed_by": event.get("closed_by"),
                    "poll": event.get("poll"),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def capsule_unlocked(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "capsule_unlocked",
                    "message_id": event.get("message_id"),
                    "chat_id": event.get("chat_id"),
                    "message": event.get("message"),
                    "capsule_type": event.get("capsule_type", "time_capsule"),
                    "title": event.get("title", ""),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def capsule_opened(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "capsule_opened",
                    "message_id": event.get("message_id"),
                    "chat_id": event.get("chat_id"),
                    "opened_by": event.get("opened_by"),
                    "opened_by_name": event.get("opened_by_name", ""),
                    "capsule_type": event.get("capsule_type", "time_capsule"),
                    "reveal_style": event.get("reveal_style", "animated"),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def _send_error(self, detail):
        await self.send(
            text_data=json.dumps(
                {"type": "error", "detail": detail},
                cls=DjangoJSONEncoder,
            )
        )

    @sync_to_async
    def _check_send_allowed(self, user_id, conversation_id):
        from django.contrib.auth import get_user_model

        from .models import Conversation
        from .utils import check_message_flood, check_send_permission

        user = get_user_model().objects.get(id=user_id)

        allowed, retry_after = check_message_flood(user)
        if not allowed:
            return False, f"You are sending messages too quickly. Retry in {retry_after}s."

        conversation = Conversation.objects.get(id=conversation_id)
        return check_send_permission(user, conversation)

    @sync_to_async
    def _check_media_allowed(self, user_id, conversation_id):
        from .chat_permissions import check_chat_media_permission

        return check_chat_media_permission(conversation_id, user_id)

    @sync_to_async
    def _is_participant(self, user_id, conversation_id):
        from .models import ConversationParticipant

        return ConversationParticipant.objects.filter(
            user_id=user_id, conversation_id=conversation_id
        ).exists()

    @sync_to_async
    def _partner_presence(self, user):
        from accounts.presence import partner_presence

        try:
            return partner_presence(self.conversation_id, user)
        except Exception:  # Never worth refusing the chat for.
            logging.getLogger(__name__).exception("presence lookup failed")
            return None

    @sync_to_async
    def _create_message(
        self,
        user_id,
        conversation_id,
        content,
        ciphertext="",
        sender_device_id="",
        encryption_version=1,
    ):
        from django.db.models import F

        from .models import Conversation, ConversationParticipant, Message
        from .serializers import MessageSerializer

        is_encrypted = bool(ciphertext)
        msg = Message.objects.create(
            conversation_id=conversation_id,
            sender_id=user_id,
            content="" if is_encrypted else content,
            ciphertext=ciphertext,
            is_encrypted=is_encrypted,
            encryption_version=encryption_version if is_encrypted else 0,
            sender_device_id=sender_device_id if is_encrypted else "",
        )
        Conversation.objects.filter(id=conversation_id).update(
            updated_at=timezone.now()
        )
        ConversationParticipant.objects.filter(conversation_id=conversation_id).exclude(
            user_id=user_id
        ).update(unread_count=F("unread_count") + 1, deleted_at=None)
        from .utils import notify_new_message

        notify_new_message(msg)
        return MessageSerializer(msg).data

    @sync_to_async
    def _create_attachment_message(self, user_id, conversation_id, att_type, att_payload):
        import json
        from django.db.models import F
        from django.utils import timezone
        from .models import Conversation, ConversationParticipant, Message
        from .serializers import MessageSerializer

        att_type = (att_type or "").lower()
        if att_type in ("contacts", "contact"):
            msg = Message.objects.create(
                conversation_id=conversation_id,
                sender_id=user_id,
                content=json.dumps({
                    "attachment_type": "contact",
                    "name": att_payload.get("name", ""),
                    "phone": att_payload.get("phone", ""),
                    "exi_id": att_payload.get("exi_id", ""),
                    "email": att_payload.get("email", ""),
                    "organization": att_payload.get("organization", ""),
                    "notes": att_payload.get("notes", ""),
                }),
                message_type="contact",
                status="sent",
            )
        elif att_type in ("location", "geo"):
            msg = Message.objects.create(
                conversation_id=conversation_id,
                sender_id=user_id,
                content=json.dumps({
                    "attachment_type": "location",
                    "latitude": float(att_payload.get("latitude", 0)),
                    "longitude": float(att_payload.get("longitude", 0)),
                    "name": att_payload.get("name", ""),
                    "address": att_payload.get("address", ""),
                    "is_live": bool(att_payload.get("is_live", False)),
                    "live_duration_minutes": int(att_payload.get("live_duration_minutes", 0)),
                }),
                message_type="location",
                status="sent",
            )
        elif att_type in ("time_capsule", "capsule", "secret_letter", "letter"):
            from datetime import datetime, timedelta
            preset = att_payload.get("unlock_preset") or "custom"
            unlock_str = att_payload.get("unlock_at")
            now = timezone.now()

            if preset == "tomorrow":
                unlock_at = now + timedelta(days=1)
            elif preset == "one_week":
                unlock_at = now + timedelta(days=7)
            elif preset == "one_month":
                unlock_at = now + timedelta(days=30)
            elif unlock_str:
                try:
                    unlock_at = datetime.fromisoformat(unlock_str.replace("Z", "+00:00"))
                    if timezone.is_naive(unlock_at):
                        unlock_at = timezone.make_aware(unlock_at)
                except Exception:
                    unlock_at = now + timedelta(days=1)
            else:
                unlock_at = now + timedelta(days=1)

            capsule_type = "secret_letter" if att_type in ("secret_letter", "letter") else att_payload.get("capsule_type", "time_capsule")
            if att_payload.get("capsule_type") in ("secret_letter", "letter"):
                capsule_type = "secret_letter"

            passcode = (att_payload.get("passcode") or "").strip()
            secret_note = att_payload.get("content") or att_payload.get("note") or att_payload.get("secret_content") or ""

            msg = Message.objects.create(
                conversation_id=conversation_id,
                sender_id=user_id,
                content=json.dumps({
                    "attachment_type": "time_capsule",
                    "capsule_type": capsule_type,
                    "title": att_payload.get("title") or ("Secret Letter" if capsule_type == "secret_letter" else "Time Capsule"),
                    "occasion": att_payload.get("occasion", "secret"),
                    "secret_content": secret_note,
                    "note": secret_note,
                    "memories": att_payload.get("memories", []),
                    "unlock_preset": preset,
                    "reveal_style": att_payload.get("reveal_style", "animated"),
                    "letter_theme": att_payload.get("letter_theme", "classic"),
                    "passcode": passcode,
                    "has_passcode": bool(passcode),
                    "passcode_hint": att_payload.get("passcode_hint", ""),
                    "lock_hint": att_payload.get("lock_hint", ""),
                    "theme": att_payload.get("theme", "golden"),
                    "unlock_at": unlock_at.isoformat(),
                    "sealed_at": now.isoformat(),
                    "is_unlocked": False,
                    "is_opened": False,
                }),
                message_type="capsule",
                scheduled_for=unlock_at,
                is_scheduled=True,
                status="scheduled",
            )
        elif att_type in ("exi_pop", "pop"):
            from .exi_pops import pop_content
            from .serializers import ExiPopAttachmentSerializer

            pop_ser = ExiPopAttachmentSerializer(data=att_payload.get("exi_pop") or att_payload)
            if not pop_ser.is_valid():
                logging.getLogger(__name__).warning("Rejected EXI Pop over WebSocket: %s", pop_ser.errors)
                return None
            msg = Message.objects.create(
                conversation_id=conversation_id,
                sender_id=user_id,
                content=json.dumps(pop_content(pop_ser.validated_data, timezone.now().isoformat())),
                message_type="exi_pop",
                status="sent",
            )
        elif att_type in ("poll", "polls"):
            import uuid
            options_list = []
            raw_options = att_payload.get("options", [])
            for idx, opt_text in enumerate(raw_options, start=1):
                options_list.append({
                    "id": f"opt-{idx}-{uuid.uuid4().hex[:6]}",
                    "text": str(opt_text),
                    "voter_ids": [],
                })
            expires_at = att_payload.get("expires_at")
            msg = Message.objects.create(
                conversation_id=conversation_id,
                sender_id=user_id,
                content=json.dumps({
                    "attachment_type": "poll",
                    "question": att_payload.get("question", "Poll"),
                    "options": options_list,
                    "allow_multiple_answers": bool(att_payload.get("allow_multiple_answers", False)),
                    "is_anonymous": bool(att_payload.get("is_anonymous", False)),
                    "is_closed": False,
                    "expires_at": expires_at,
                    "created_at": timezone.now().isoformat(),
                    "created_by": user_id,
                }),
                message_type="poll",
                status="sent",
            )
        elif att_type in ("business", "business_card"):
            biz_id = att_payload.get("business_id")
            from accounts.business_card import shows_seal
            from accounts.user_preferences import get_section_preferences, update_section_preferences
            from django.contrib.auth import get_user_model
            User = get_user_model()
            biz_user = User.objects.filter(id=biz_id).first() if biz_id else None
            biz_prefs = {}
            if biz_user:
                biz_prefs = get_section_preferences(biz_user.id, "business") or {}
                biz_prefs["recommendation_count"] = biz_prefs.get("recommendation_count", 0) + 1
                update_section_preferences(biz_user.id, "business", biz_prefs)

            share_ident = (biz_user.exi_id if biz_user else None) or att_payload.get("business_exi_id") or str(biz_user.id if biz_user else biz_id or "")
            note_str = att_payload.get("personal_message") or att_payload.get("note", "")

            msg = Message.objects.create(
                conversation_id=conversation_id,
                sender_id=user_id,
                content=json.dumps({
                    "attachment_type": "business",
                    "business_id": biz_id,
                    "business_exi_id": biz_user.exi_id if biz_user else att_payload.get("business_exi_id", ""),
                    "business_name": (biz_user.business_name if biz_user else None) or att_payload.get("business_name", "Business"),
                    "category": att_payload.get("category", "General"),
                    "address": (biz_user.business_address if biz_user else None) or att_payload.get("address", ""),
                    "website": (biz_user.business_website if biz_user else None) or att_payload.get("website", ""),
                    "note": note_str,
                    "personal_message": note_str,
                    "share_url": f"https://exi.chat/biz/{share_ident}" if share_ident else "",
                    "profile_url": f"/api/business/{share_ident}/public/" if share_ident else "",
                    "enquiry_url": f"/api/business/{share_ident}/enquire/" if share_ident else "",
                    "can_chat": True,
                    "can_enquire": True,
                    "recommended_by_id": user_id,
                    "rating": biz_prefs.get("rating", 4.9),
                    "is_verified": shows_seal(biz_user, biz_prefs),
                    "created_at": timezone.now().isoformat(),
                }),
                message_type="business",
                status="sent",
            )
        else:
            return None

        Conversation.objects.filter(id=conversation_id).update(updated_at=timezone.now())
        ConversationParticipant.objects.filter(conversation_id=conversation_id).exclude(
            user_id=user_id
        ).update(unread_count=F("unread_count") + 1, deleted_at=None)

        from .utils import notify_new_message
        notify_new_message(msg)
        return MessageSerializer(msg).data

    @sync_to_async
    def _mark_exi_pop_opened(self, user_id, conversation_id, message_id):
        import json
        from django.contrib.auth import get_user_model
        from .models import Message

        try:
            msg = Message.objects.get(id=message_id, conversation_id=conversation_id, message_type="exi_pop")
            try:
                data = json.loads(msg.content)
            except Exception:
                data = {}
            data["is_opened"] = True
            data["opened_by"] = user_id
            msg.content = json.dumps(data)
            msg.save(update_fields=["content"])

            User = get_user_model()
            u = User.objects.filter(id=user_id).first()
            name = getattr(u, "display_name", None) or getattr(u, "username", "User")
            return {
                "message_id": str(msg.id),
                "opened_by": user_id,
                "opened_by_name": name,
                "pop_type": data.get("pop_type", "confetti"),
                "effect": data.get("effect", "burst"),
                "sound": data.get("sound", "pop"),
                "intensity": data.get("intensity", "classic"),
                "seed": data.get("seed", 0),
                "combo": data.get("combo", 1),
            }
        except Exception:
            return None

    @sync_to_async
    def _record_poll_vote(self, user_id, conversation_id, message_id, option_ids):
        import json
        from django.contrib.auth import get_user_model
        from .models import Message
        from .serializers import MessageSerializer

        try:
            msg = Message.objects.get(id=message_id, conversation_id=conversation_id, message_type="poll")
            data = json.loads(msg.content)
            if data.get("is_closed"):
                return None
            options = data.get("options", [])
            allow_multi = data.get("allow_multiple_answers", False)
            selected_set = set(option_ids)
            for opt in options:
                voters = opt.setdefault("voter_ids", [])
                if opt["id"] in selected_set:
                    if user_id not in voters:
                        voters.append(user_id)
                else:
                    if not allow_multi and user_id in voters:
                        voters.remove(user_id)
            msg.content = json.dumps(data)
            msg.save(update_fields=["content"])

            User = get_user_model()
            u = User.objects.filter(id=user_id).first()
            name = getattr(u, "display_name", None) or getattr(u, "username", "User")
            msg_ser = MessageSerializer(msg)
            return {
                "message_id": str(msg.id),
                "chat_id": str(conversation_id),
                "poll": msg_ser.data.get("attachment_data") or {},
                "voted_by": user_id,
                "voted_by_name": name,
            }
        except Exception:
            return None

    @sync_to_async
    def _update_message_status(self, user_id, message_id, new_status):
        from django.contrib.auth import get_user_model

        from .models import ConversationParticipant, Message
        from .serializers import MessageSerializer
        from .utils import (
            advance_message_status,
            broadcast_badge_update,
            broadcast_inbox_event,
            get_badge_count,
            read_receipts_enabled,
        )

        try:
            msg = Message.objects.get(id=message_id)
        except Message.DoesNotExist:
            return None

        if msg.sender_id == user_id:
            return None
        if not ConversationParticipant.objects.filter(
            user_id=user_id, conversation_id=msg.conversation_id
        ).exists():
            return None

        user = get_user_model().objects.get(id=user_id)
        share_receipt = new_status == "delivered" or read_receipts_enabled(user)

        advanced = share_receipt and advance_message_status(msg, new_status)

        if new_status == "read":
            ConversationParticipant.objects.filter(
                user_id=user_id, conversation_id=msg.conversation_id
            ).update(unread_count=0)
            broadcast_badge_update(user_id, get_badge_count(user))
            # Their other devices clear the chat's unread count too.
            broadcast_inbox_event(user_id, "chat_read", msg.conversation_id, sender_id=user_id)

        # Nothing new to tell the sender.
        if not advanced:
            return None

        # The room hears it from the caller; the sender's inbox, wherever
        # they are in the app, hears it here.
        from .utils import notify_sender_of_status

        notify_sender_of_status(msg.conversation_id, msg.id, new_status, msg.sender_id)
        return MessageSerializer(msg).data


class UserCallConsumer(_DeviceSessionMixin, AsyncWebsocketConsumer):
    """Receive incoming/outgoing call notifications for the authenticated user."""

    async def connect(self):
        user = self.scope['user']
        if user.is_anonymous:
            await self.close()
            return

        self.user_group = f'user_calls_{user.id}'
        await self.channel_layer.group_add(self.user_group, self.channel_name)
        await self._join_session_group()
        await self.accept()
        await self._mark_socket()

        # Called while offline: a call still ringing for this user was placed
        # before this socket existed, so its `incoming_call` was never seen.
        # Deliver it now and tell the caller it is ringing here.
        for call_data in await self._deliver_pending_calls(user.id):
            await self.send(
                text_data=json.dumps(
                    {'type': 'incoming_call', 'call': call_data},
                    cls=DjangoJSONEncoder,
                )
            )

    async def disconnect(self, close_code):
        if hasattr(self, 'user_group'):
            await self.channel_layer.group_discard(self.user_group, self.channel_name)
            from .utils import clear_call_socket

            await sync_to_async(clear_call_socket)(self.scope['user'].id, self.channel_name)
            self._watch_drop()
        await self._leave_session_group()

    def _watch_drop(self):
        """Marks the device offline if it doesn't reconnect shortly. In a task
        of its own: the server gives `disconnect` little time to finish."""
        from accounts import sessions

        sid = (self.scope.get('login_session') or {}).get('sid')
        if not sid:
            return
        user_id, channel_name, at = self.scope['user'].id, self.channel_name, timezone.now()

        async def settle():
            await asyncio.sleep(sessions.DROP_GRACE_SECONDS)
            try:
                await sync_to_async(sessions.device_dropped)(user_id, sid, channel_name, at)
            except Exception:
                call_log.exception('presence after a dropped socket failed for %s', user_id)

        task = asyncio.create_task(settle())
        _drop_watches.add(task)  # The loop itself keeps only a weak reference.
        task.add_done_callback(_drop_watches.discard)

    async def receive(self, text_data=None, bytes_data=None):
        try:
            data = json.loads(text_data or '')
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        action = data.get('action')
        if action == 'ping':
            await self._mark_socket()
            await self.send(text_data=json.dumps({'type': 'pong'}))
        elif action == 'call_caption':
            # What this person just said in their call (speech-to-text on
            # their phone): relayed to whoever has captions on.
            await self._relay_caption(data)
        elif action == 'call_reaction':
            # An emoji tapped during a call: shown to everyone else in it.
            await self._relay_reaction(data)

    async def _relay_reaction(self, data):
        from .call_reactions import ReactionError, relay

        call_id = str(data.get('call_id') or '')
        try:
            await sync_to_async(relay)(call_id, self.scope['user'], data.get('emoji'))
        except ReactionError as exc:
            await self.send(text_data=json.dumps({
                'type': 'call_reaction_error', 'call_id': call_id,
                'code': exc.code, 'detail': exc.detail,
            }))
        except Exception:
            call_log.exception('reaction relay for call %s failed', call_id)

    async def call_reaction_event(self, event):
        await self.send(
            text_data=json.dumps(
                {'type': 'call_reaction', 'reaction': event.get('reaction')},
                cls=DjangoJSONEncoder,
            )
        )

    async def _relay_caption(self, data):
        from .call_captions import CaptionError, relay

        call_id = str(data.get('call_id') or '')
        try:
            await sync_to_async(relay)(
                call_id,
                self.scope['user'],
                data.get('text'),
                final=data.get('final') is True,
                segment=data.get('segment'),
            )
        except CaptionError as exc:
            if exc.code == 'rate_limited':
                return  # dropped quietly: the next line catches up
            await self.send(text_data=json.dumps({
                'type': 'call_caption_error', 'call_id': call_id,
                'code': exc.code, 'detail': exc.detail,
            }))
        except Exception:
            call_log.exception('caption relay for call %s failed', call_id)

    async def caption_event(self, event):
        await self.send(
            text_data=json.dumps(
                {'type': 'call_caption', 'caption': event.get('caption')},
                cls=DjangoJSONEncoder,
            )
        )

    async def _mark_socket(self):
        from .utils import mark_call_socket

        from accounts.sessions import keep_device_online

        user_id = self.scope['user'].id
        await sync_to_async(mark_call_socket)(user_id, self.channel_name)
        sid = (self.scope.get('login_session') or {}).get('sid')
        await sync_to_async(keep_device_online)(user_id, sid, self.channel_name)

    @sync_to_async
    def _deliver_pending_calls(self, user_id):
        from .call_lifecycle import RING_TIMEOUT
        from .models import Call
        from .utils import _serialize_call, mark_call_ringing

        calls = Call.objects.select_related('caller', 'callee', 'conversation').filter(
            callee_id=user_id,
            status='ringing',
            started_at__gte=timezone.now() - RING_TIMEOUT,
        )
        delivered = []
        for call in calls:
            delivered.append(_serialize_call(call))
            mark_call_ringing(call)

        from django.contrib.auth import get_user_model
        from .group_calls import pending_rings, report_ringing

        user = get_user_model().objects.get(id=user_id)
        for call in pending_rings(user_id):
            delivered.append(_serialize_call(call))
            report_ringing(call, user)
        return delivered

    async def message_status_event(self, event):
        """A message of yours was delivered or read (chats/utils.py
        broadcast_message_status), for the inbox and loaded threads."""
        await self.send(
            text_data=json.dumps(
                {
                    'type': 'message_status',
                    'chat_id': event.get('chat_id'),
                    'message_id': event.get('message_id'),
                    'status': event.get('status'),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def presence_update(self, event):
        """Someone you chat with came online or left (accounts/presence.py)."""
        await self.send(text_data=json.dumps(event, cls=DjangoJSONEncoder))

    async def profile_updated(self, event):
        """Someone you chat with changed their profile or who may see it."""
        await self.send(
            text_data=json.dumps(
                {'type': 'profile_updated', 'user_id': event.get('user_id')},
                cls=DjangoJSONEncoder,
            )
        )

    async def inbox_event(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    'type': event['event_type'],
                    'chat_id': event.get('chat_id'),
                    'message_id': event.get('message_id'),
                    'sender_id': event.get('sender_id'),
                    'message_type': event.get('message_type'),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def typing_event(self, event):
        """Someone is typing in one of your chats: the inbox shows it."""
        await self.send(
            text_data=json.dumps(
                {
                    'type': 'chat_typing',
                    'chat_id': event.get('chat_id'),
                    'user_id': event.get('user_id'),
                    'is_typing': event.get('is_typing', False),
                    'activity': event.get('activity', 'typing'),
                    'ttl': event.get('ttl'),
                    'display_name': event.get('display_name', ''),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def call_event(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    'type': event['event_type'],
                    'call': event['payload'],
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def status_event(self, event):
        """A contact's status went up or down: the tray refreshes."""
        await self.send(
            text_data=json.dumps(
                {
                    'type': event.get('event_type', 'status_update'),
                    'status_id': event.get('status_id'),
                    'user_id': event.get('user_id'),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def live_note_event(self, event):
        """A contact (or you, on another device) set, edited or cleared a
        live note: the app applies it in place, no refetch needed."""
        await self.send(
            text_data=json.dumps(
                {
                    'type': 'live_note_updated',
                    'user_id': event.get('user_id'),
                    'user': event.get('user'),
                    'action': event.get('action', 'set'),
                    'live_note': event.get('live_note'),
                    'version': event.get('version'),
                    'sent_at': event.get('sent_at'),
                },
                cls=DjangoJSONEncoder,
            )
        )

    async def notification_event(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    'type': event['event_type'],
                    'notification': event.get('payload'),
                    'badge_count': event.get('badge_count', 0),
                },
                cls=DjangoJSONEncoder,
            )
        )


class CallSignalingConsumer(_DeviceSessionMixin, AsyncWebsocketConsumer):
    """WebRTC signaling: offer, answer, ICE candidates."""

    async def connect(self):
        self.call_id = self.scope['url_route']['kwargs']['call_id']
        self.room_group = f'call_{self.call_id}'
        user = self.scope['user']

        if user.is_anonymous:
            await self.close()
            return

        is_participant = await self._is_call_participant(user.id, self.call_id)
        if not is_participant:
            await self.close()
            return

        await self.channel_layer.group_add(self.room_group, self.channel_name)
        await self._join_session_group()
        await self.accept()
        backlog = await self._signal_backlog(user.id)
        call_log.info(
            'call %s: user %s socket connected, replaying %s',
            self.call_id, user.id, [s['signal_type'] for s in backlog],
        )
        # Catch up on what the other side sent while this socket was down.
        for signal in backlog:
            await self.send(
                text_data=json.dumps(
                    {
                        'type': signal['signal_type'],
                        'sender_id': signal['sender_id'],
                        'data': signal['data'],
                    },
                    cls=DjangoJSONEncoder,
                )
            )

    async def disconnect(self, close_code):
        if hasattr(self, 'room_group'):
            call_log.info(
                'call %s: user %s socket closed (code %s)',
                self.call_id, getattr(self.scope.get('user'), 'id', None), close_code,
            )
            await self.channel_layer.group_discard(self.room_group, self.channel_name)
        await self._leave_session_group()

    async def receive(self, text_data):
        try:
            data = json.loads(text_data or '')
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        action = data.get('action')

        if action in ('heartbeat', 'offer', 'answer', 'ice_candidate'):
            # Any frame from a participant proves the call is still in use.
            await self._touch_heartbeat(self.call_id, self.scope['user'].id)
        if action == 'heartbeat':
            return

        if action in ('offer', 'answer', 'ice_candidate'):
            payload = data.get('sdp') if action in ('offer', 'answer') else data.get('candidate')
            if not payload:
                await self.send(
                    text_data=json.dumps(
                        {'type': 'error', 'detail': 'Missing SDP or candidate.'},
                        cls=DjangoJSONEncoder,
                    )
                )
                return

            signal_type = 'ice_candidate' if action == 'ice_candidate' else action
            call_log.info(
                'call %s: user %s sent %s', self.call_id, self.scope['user'].id, signal_type,
            )
            await sync_to_async(broadcast_call_signal)(
                self.call_id,
                self.scope['user'].id,
                signal_type,
                payload,
            )

    async def webrtc_signal(self, event):
        if event['sender_id'] == self.scope['user'].id:
            return
        await self.send(
            text_data=json.dumps(
                {
                    'type': event['signal_type'],
                    'sender_id': event['sender_id'],
                    'data': event['data'],
                },
                cls=DjangoJSONEncoder,
            )
        )

    @sync_to_async
    def _touch_heartbeat(self, call_id, user_id):
        from .call_lifecycle import touch_heartbeat

        touch_heartbeat(call_id, user_id)

    @sync_to_async
    def _signal_backlog(self, user_id):
        from .utils import call_signal_backlog

        return call_signal_backlog(self.call_id, user_id)

    @sync_to_async
    def _is_call_participant(self, user_id, call_id):
        from .models import Call

        return Call.objects.filter(id=call_id).filter(
            models.Q(caller_id=user_id) | models.Q(callee_id=user_id)
        ).exists()


class LiveNotesConsumer(_DeviceSessionMixin, AsyncWebsocketConsumer):
    """Real-time WebSocket for Live Notes updates, setting, clearing, and feed."""

    async def connect(self):
        user = self.scope["user"]
        if user.is_anonymous:
            await self.close()
            return

        self.notes_group = f"user_notes_{user.id}"
        await self.channel_layer.group_add(self.notes_group, self.channel_name)
        await self._join_session_group()
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, "notes_group"):
            await self.channel_layer.group_discard(self.notes_group, self.channel_name)
        await self._leave_session_group()

    async def receive(self, text_data):
        try:
            data = json.loads(text_data or "")
        except (TypeError, ValueError):
            await self.send(text_data=json.dumps({"type": "error", "detail": "Invalid JSON."}))
            return
        if not isinstance(data, dict):
            return

        action = data.get("action")
        user = self.scope["user"]

        if action == "ping":
            await self.send(text_data=json.dumps({"type": "pong"}))
        elif action == "get_feed":
            from accounts.live_notes import get_contacts_live_notes_feed, get_live_note

            my_note = await sync_to_async(get_live_note)(user.id)
            feed = await sync_to_async(get_contacts_live_notes_feed)(user)
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "live_notes_feed",
                        "my_note": my_note,
                        "count": len(feed),
                        "feed": feed,
                    },
                    cls=DjangoJSONEncoder,
                )
            )
        elif action == "set_note":
            from accounts.live_notes import set_live_note

            note, err = await sync_to_async(set_live_note)(user, data)
            if err:
                await self.send(text_data=json.dumps({"type": "error", "detail": err}))
                return
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "live_note_set",
                        "live_note": note,
                    },
                    cls=DjangoJSONEncoder,
                )
            )
        elif action == "clear_note":
            from accounts.live_notes import clear_live_note

            res = await sync_to_async(clear_live_note)(user)
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "live_note_cleared",
                        **res,
                    },
                    cls=DjangoJSONEncoder,
                )
            )

    async def live_note_updated(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "live_note_updated",
                    "user_id": event.get("user_id"),
                    "user": event.get("user"),
                    "action": event.get("action", "set"),
                    "live_note": event.get("live_note"),
                    "version": event.get("version"),
                    "sent_at": event.get("sent_at"),
                },
                cls=DjangoJSONEncoder,
            )
        )
