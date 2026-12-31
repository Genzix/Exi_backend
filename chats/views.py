import logging
import re
import time
import uuid
from django.core.cache import cache
from django.db import models, transaction
from django.db.models import Exists, F, OuterRef, Sum
from django.http import FileResponse, HttpResponse
from django.urls import reverse
from rest_framework import generics, permissions, status
from rest_framework.parsers import FormParser, MultiPartParser, JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView
from django.utils import timezone
from django.contrib.auth import get_user_model

logger = logging.getLogger(__name__)

from accounts.serializers import PublicProfileSerializer
from .utils import blocked_user_ids, is_blocked
from .models import Conversation, ConversationParticipant, Message, MessageClearance, Media, Call
from .serializers import (
    CallSerializer, CallSignalSerializer, InitiateCallSerializer,
    MediaCompleteSerializer, MediaSerializer, MediaUploadUrlSerializer,
    MessageSearchResultSerializer,
    RecentConversationSerializer,
    ConversationDetailSerializer,
    MediaMessageUploadSerializer,
    MessageSerializer,
    SendMessageSerializer,
    StartConversationSerializer,
    ContactAttachmentSerializer,
    LocationAttachmentSerializer,
    TimeCapsuleAttachmentSerializer,
    LETTER_THEME_CONFIG,
    ExiPopAttachmentSerializer,
    PollCreateSerializer,
    PollVoteSerializer,
    UnifiedAttachmentSerializer,
    AUDIO_MAX_DURATION_SECONDS,
    MEDIA_MAX_FILE_SIZES,
    resolved_mime_type,
)
from .exi_pops import (
    EXI_POP_CATEGORIES,
    EXI_POP_INTENSITIES,
    POP_TYPE_IDS,
    catalogue as exi_pop_catalogue,
    pop_content,
)
from .utils import broadcast_attachment_update, broadcast_chat_message, broadcast_message_status
from .albums import album_fields

User = get_user_model()


# 1. /api/chats/
class RecentConversationsView(generics.ListAPIView):
    serializer_class = RecentConversationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        from .chat_lock import get_chat_lock_state

        user = self.request.user
        archived = self.request.query_params.get("archived", "false").lower() == "true"
        qs = ConversationParticipant.objects.filter(
            user=user,
            deleted_at__isnull=True,
            is_archived=archived,
        ).select_related("conversation")

        lock_state = get_chat_lock_state(user.id)
        if lock_state["hide_locked_chats"] and lock_state["locked_chat_ids"]:
            qs = qs.exclude(conversation_id__in=lock_state["locked_chat_ids"])

        return qs.order_by("-is_pinned", "-conversation__updated_at")


# 1b. /api/chats/start/
class StartConversationView(APIView):
    """Get or create a direct conversation with another user (by user_id or exi_id)."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = StartConversationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        other = serializer.validated_data["other_user"]
        if other.id == request.user.id:
            return Response(
                {"detail": "Cannot start a chat with yourself."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if is_blocked(request.user, other):
            return Response(
                {"detail": "Cannot start a chat with this user."},
                status=status.HTTP_403_FORBIDDEN,
            )

        from accounts.utils import can_message

        if not can_message(request.user, other):
            return Response(
                {"detail": "This user does not accept messages from you."},
                status=status.HTTP_403_FORBIDDEN,
            )

        conversation, participant = open_direct_conversation(
            request.user,
            other,
            via_exi_id=bool(serializer.validated_data.get("via_exi_id")),
        )

        from .chat_permissions import (
            get_chat_connection_flow_data,
            normalize_permissions,
            update_chat_permissions,
        )

        norm_perms = normalize_permissions(request.data)
        if norm_perms:
            update_chat_permissions(conversation.id, request.user.id, request.data)

        payload = RecentConversationSerializer(participant, context={"request": request}).data
        flow = get_chat_connection_flow_data(conversation.id, request.user, request=request)
        payload["connection_source"] = flow.get("connection_source")
        payload["banner_text"] = flow.get("banner_text")
        payload["chips"] = flow.get("chips", [])

        return Response(payload, status=status.HTTP_200_OK)


def get_or_create_direct_conversation(user, other):
    """The direct conversation between [user] and [other], made if none."""
    existing = (
        Conversation.objects.filter(type="direct", participants=user)
        .filter(participants=other)
        .distinct()
        .first()
    )
    if existing:
        ConversationParticipant.objects.get_or_create(conversation=existing, user=user)
        ConversationParticipant.objects.get_or_create(conversation=existing, user=other)
        return existing

    with transaction.atomic():
        from accounts.user_preferences import get_section_preferences
        chat_prefs = get_section_preferences(user.id, "chats")
        default_timer = chat_prefs.get("default_disappearing_timer") if chat_prefs.get("apply_disappearing_to_new_chats", True) else None
        conversation = Conversation.objects.create(
            type="direct",
            disappearing_duration=default_timer if default_timer else None
        )
        ConversationParticipant.objects.create(conversation=conversation, user=user)
        ConversationParticipant.objects.create(conversation=conversation, user=other)
    return conversation


def open_direct_conversation(user, other, via_exi_id=False):
    """[user]'s direct chat with [other], ready to send in: made if there is
    none, brought back if [user] had deleted it, and given its connection
    permissions the first time. Returns (conversation, user's participant).

    Shared by "start chat" and by anything else that opens a chat on the
    user's behalf (a reply to someone's status).
    """
    from .chat_permissions import (
        apply_contact_connection_permissions,
        get_chat_permissions_record,
        get_saved_contact_connection,
    )

    conversation = get_or_create_direct_conversation(user, other)
    participant = ConversationParticipant.objects.get(user=user, conversation=conversation)
    # If previously soft-deleted, restore for this user
    if participant.deleted_at is not None:
        participant.deleted_at = None
        participant.save(update_fields=["deleted_at"])

    # Initialize permissions when first starting/joining a direct chat
    existing_record = get_chat_permissions_record(conversation.id)
    if not existing_record.get("participants"):
        my_saved = get_saved_contact_connection(user.id, other)
        other_saved = get_saved_contact_connection(other.id, user)
        if my_saved:
            source = my_saved.get("addition_method") or (
                "phone" if my_saved.get("phone_number") else "exi_id"
            )
        elif other_saved:
            source = other_saved.get("addition_method") or (
                "phone" if other_saved.get("phone_number") else "exi_id"
            )
        elif via_exi_id:
            source = "exi_id"
        else:
            source = "phone"

        apply_contact_connection_permissions(
            conversation.id,
            user.id,
            other.id,
            source=source,
            user_permissions=my_saved.get("permissions") if isinstance(my_saved, dict) else None,
            other_permissions=other_saved.get("permissions") if isinstance(other_saved, dict) else None,
        )
    return conversation, participant


# 2. /api/chats/search/  (legacy — use /api/search/chats/)
class SearchChatsView(generics.ListAPIView):
    serializer_class = RecentConversationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        f = self.request.query_params.get("filter") or self.request.query_params.get("type") or "all"
        return search_chats_queryset(self.request.user, get_query_param(self.request), filter_type=f)


# 3. /api/chats/users/search/  (legacy — use /api/search/users/)
class SearchUsersView(generics.ListAPIView):
    serializer_class = PublicProfileSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return search_users_queryset(self.request.user, get_query_param(self.request))


# 4. /api/chats/unread-count/
class TotalUnreadCountView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .utils import get_badge_count, get_notification_unread_count

        badge_count = get_badge_count(request.user)
        notification_unread = get_notification_unread_count(request.user)
        return Response(
            {
                "unread_count": badge_count,
                "badge_count": badge_count,
                "notification_unread_count": notification_unread,
            }
        )


# 5. /api/chats/{chat_id}/
class ChatDetailsView(generics.RetrieveAPIView):
    serializer_class = ConversationDetailSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = "conversation_id"
    lookup_url_kwarg = "chat_id"

    def get_queryset(self):
        return ConversationParticipant.objects.filter(
            user=self.request.user, deleted_at__isnull=True
        ).select_related("conversation")

    def patch(self, request, chat_id):
        participant = self.get_object()
        from .chat_permissions import (
            broadcast_chat_permissions_update,
            normalize_permissions,
            update_chat_permissions,
        )
        norm_perms = normalize_permissions(request.data)
        if norm_perms:
            update_chat_permissions(participant.conversation_id, request.user.id, request.data)
            broadcast_chat_permissions_update(participant.conversation_id, request.user.id)
        return Response(
            ConversationDetailSerializer(participant, context={"request": request}).data
        )

    def post(self, request, chat_id):
        return self.patch(request, chat_id)


# 6. /api/chats/{chat_id}/pin/
class PinChatView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id
            )
            participant.is_pinned = not participant.is_pinned
            participant.save(update_fields=["is_pinned"])
            action = "pinned" if participant.is_pinned else "unpinned"
            return Response(
                {
                    "detail": f"Chat {action} successfully.",
                    "is_pinned": participant.is_pinned,
                }
            )
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )


# 7. /api/chats/{chat_id}/archive/
class ArchiveChatView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
            return Response({
                "chat_id": str(chat_id),
                "title": "Archive Chat",
                "subtitle": "Unarchive this conversation" if participant.is_archived else "Archive this conversation",
                "is_archived": participant.is_archived,
                "status": "archived" if participant.is_archived else "active",
            })
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

    def patch(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
            req_data = request.data if hasattr(request, "data") and isinstance(request.data, dict) else {}
            if "is_archived" in req_data:
                participant.is_archived = str(req_data["is_archived"]).lower() in ("true", "1", "yes")
            elif req_data.get("action") == "archive":
                participant.is_archived = True
            elif req_data.get("action") == "unarchive":
                participant.is_archived = False
            else:
                participant.is_archived = not participant.is_archived

            participant.save(update_fields=["is_archived"])
            action = "archived" if participant.is_archived else "unarchived"
            return Response(
                {
                    "chat_id": str(chat_id),
                    "title": "Archive Chat",
                    "subtitle": "Unarchive this conversation" if participant.is_archived else "Archive this conversation",
                    "detail": f"Chat {action} successfully.",
                    "is_archived": participant.is_archived,
                    "status": action,
                }
            )
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

    def post(self, request, chat_id):
        return self.patch(request, chat_id)


class MuteChatView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id
            )
            return Response({
                "chat_id": str(chat_id),
                "is_muted": participant.is_muted,
            })
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

    def post(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id
            )
            participant.is_muted = True
            participant.save(update_fields=["is_muted"])
            return Response({"detail": "Chat muted successfully.", "is_muted": True})
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )


class UnmuteChatView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id
            )
            participant.is_muted = False
            participant.save(update_fields=["is_muted"])
            return Response({"detail": "Chat unmuted successfully.", "is_muted": False})
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )


# 8. /api/chats/{chat_id}/delete/
class DeleteChatView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
            return Response({
                "chat_id": str(chat_id),
                "title": "Delete Conversation",
                "subtitle": "Delete this conversation permanently",
                "action_url": f"/api/chats/{chat_id}/delete/",
            })
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

    def delete(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.select_related("conversation").get(
                user=request.user, conversation_id=chat_id
            )
            conversation = participant.conversation
            now = timezone.now()

            if conversation.type == "group":
                from .group_views import _get_group_meta, _save_group_meta, _drop_admin
                meta = _get_group_meta(conversation.id) or {}
                is_owner = meta.get("owner_id") == request.user.id
                is_admin = request.user.id in (meta.get("admin_ids") or [])
                role = "owner" if is_owner else ("admin" if is_admin else "member")

                dissolve = bool(request.data.get("dissolve") or request.data.get("delete_for_everyone"))
                if dissolve:
                    if not (is_owner or is_admin):
                        return Response(
                            {"detail": "Only group owners or admins can delete the group."},
                            status=status.HTTP_403_FORBIDDEN,
                        )
                    ConversationParticipant.objects.filter(
                        conversation=conversation, deleted_at__isnull=True
                    ).update(deleted_at=now, is_pinned=False, is_archived=False, unread_count=0)
                    meta["dissolved"] = True
                    _save_group_meta(conversation.id, meta)
                    from .media_retention import refresh_purge_schedule
                    refresh_purge_schedule(conversation.id)
                    return Response({
                        "chat_id": str(chat_id),
                        "detail": "Group deleted successfully.",
                        "role": role,
                        "is_deleted": True,
                        "dissolved": True,
                        "deleted_at": now.isoformat(),
                    })

                # Ordinary member (or admin/owner doing local delete): exit group & delete local chat
                participant.deleted_at = now
                participant.is_pinned = False
                participant.is_archived = False
                participant.unread_count = 0
                participant.save(update_fields=["deleted_at", "is_pinned", "is_archived", "unread_count"])
                if is_admin and not is_owner:
                    _drop_admin(conversation.id, meta, request.user.id)
                return Response({
                    "chat_id": str(chat_id),
                    "detail": "Exited group and deleted local chat.",
                    "role": role,
                    "is_deleted": True,
                    "dissolved": False,
                    "deleted_at": participant.deleted_at.isoformat(),
                })

            participant.deleted_at = now
            participant.is_pinned = False
            participant.is_archived = False
            participant.unread_count = 0
            participant.save(update_fields=["deleted_at", "is_pinned", "is_archived", "unread_count"])
            return Response({
                "chat_id": str(chat_id),
                "detail": "Chat deleted successfully.",
                "title": "Delete Conversation",
                "subtitle": "Delete this conversation permanently",
                "is_deleted": True,
                "deleted_at": participant.deleted_at.isoformat(),
            })
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

    def post(self, request, chat_id):
        return self.delete(request, chat_id)


# 9. /api/chats/{chat_id}/read/
class MarkChatReadView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id
            )
            participant.unread_count = 0
            participant.save(update_fields=["unread_count"])

            from .utils import (
                get_badge_count,
                broadcast_badge_update,
                broadcast_inbox_event,
                read_receipts_enabled,
                broadcast_message_status,
            )

            share_receipt = read_receipts_enabled(request.user)
            unread_messages = list(
                Message.objects.filter(conversation_id=chat_id)
                .exclude(sender=request.user)
                .exclude(status="read")
            )
            if share_receipt:
                Message.objects.filter(conversation_id=chat_id).exclude(
                    sender=request.user
                ).exclude(status="read").update(status="read")
                # The newest per sender is enough: receipts carry every
                # earlier message of theirs along (the apps do the same).
                newest = {}
                for msg in unread_messages:
                    if msg.sender_id is None:
                        continue
                    current = newest.get(msg.sender_id)
                    if current is None or msg.created_at > current.created_at:
                        newest[msg.sender_id] = msg
                for sender_id, msg in newest.items():
                    broadcast_message_status(chat_id, msg.id, "read", sender_id=sender_id)

            badge = get_badge_count(request.user)
            broadcast_badge_update(request.user.id, badge)
            # Their other devices clear the chat's unread count too.
            broadcast_inbox_event(
                request.user.id, "chat_read", chat_id, sender_id=request.user.id
            )
            return Response(
                {
                    "detail": "Chat messages marked as read.",
                    "badge_count": badge,
                }
            )
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

    post = patch


class ClearChatView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id
            )
            return Response({
                "chat_id": str(chat_id),
                "cleared_at": participant.cleared_at.isoformat() if participant.cleared_at else None,
            })
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

    def post(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id
            )
            participant.cleared_at = timezone.now()
            participant.save(update_fields=["cleared_at"])
            return Response({"detail": "Chat cleared successfully."})
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

    def delete(self, request, chat_id):
        return self.post(request, chat_id)


class SetDisappearingMessagesView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.select_related("conversation").get(
                user=request.user, conversation_id=chat_id
            )
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

        dur = participant.conversation.disappearing_duration
        return Response({
            "chat_id": str(chat_id),
            "disappearing_duration": dur,
            "is_enabled": bool(dur and dur > 0),
            "presets": [
                {"label": "Off", "duration": 0},
                {"label": "24 Hours", "duration": 86400},
                {"label": "7 Days", "duration": 604800},
                {"label": "90 Days", "duration": 7776000},
            ]
        })

    def post(self, request, chat_id):
        duration = request.data.get('duration')
        if duration is not None:
            try:
                duration = int(duration)
                if duration < 0:
                    return Response({"detail": "Duration cannot be negative."}, status=status.HTTP_400_BAD_REQUEST)
            except (ValueError, TypeError):
                return Response({"detail": "Invalid duration."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            participant = ConversationParticipant.objects.select_related("conversation").get(
                user=request.user, conversation_id=chat_id
            )
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

        conv = participant.conversation

        # Check group permission if this is a group conversation
        if conv.type == 'group':
            from .group_views import _get_group_meta, _is_admin
            meta = _get_group_meta(chat_id) or {}
            perms = meta.get("permissions", {})
            if perms.get("change_group_info", "everyone") == "admins" and not _is_admin(request.user.id, meta):
                return Response(
                    {"detail": "Only group admins can change disappearing messages settings."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        new_duration = duration if (duration and duration > 0) else None
        old_duration = conv.disappearing_duration

        if new_duration != old_duration:
            conv.disappearing_duration = new_duration
            conv.save(update_fields=['disappearing_duration'])

            # The timer covers new messages only: Message.save() stamps each
            # one as it is sent. Messages already here must not be stamped, or
            # turning the timer on would delete the chat's whole history.
            if not new_duration:
                # Timer turned off: clear expires_at on all messages
                Message.objects.filter(
                    conversation_id=chat_id,
                ).update(expires_at=None)

            # Real-time WebSocket broadcast to conversation channel
            from .utils import broadcast_disappearing_timer, broadcast_chat_message
            broadcast_disappearing_timer(chat_id, new_duration, request.user)

            # Post a system message in the conversation
            def _format_dur(secs):
                if not secs:
                    return "off"
                if secs == 86400:
                    return "24 hours"
                if secs == 604800:
                    return "7 days"
                if secs == 7776000:
                    return "90 days"
                if secs >= 86400:
                    return f"{secs // 86400} days"
                if secs >= 3600:
                    return f"{secs // 3600} hours"
                return f"{secs} seconds"

            user_name = getattr(request.user, "display_name", "") or getattr(request.user, "first_name", "") or request.user.username
            if new_duration:
                sys_text = f"{user_name} turned on disappearing messages ({_format_dur(new_duration)})."
            else:
                sys_text = f"{user_name} turned off disappearing messages."

            sys_msg = Message.objects.create(
                conversation=conv,
                sender=request.user,
                content=sys_text,
                message_type='text',
            )
            broadcast_chat_message(chat_id, sys_msg)

        return Response({
            "detail": "Disappearing messages updated successfully.",
            "chat_id": str(chat_id),
            "disappearing_duration": new_duration,
            "is_enabled": bool(new_duration),
        })


class ReportUserView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from accounts.models import BlockedUser
        from accounts.utils import throttle_request

        from .serializers import ReportSerializer
        from .models import Report

        allowed, retry_after = throttle_request(
            request, 'report-user', limit=10, window_seconds=86400
        )
        if not allowed:
            response = Response(
                {'detail': 'Report limit reached. Try again later.', 'retry_after': retry_after},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
            response['Retry-After'] = str(retry_after)
            return response

        reported_user_id = request.data.get('reported_user')
        conversation_id = request.data.get('conversation')
        reason = request.data.get('reason')
        notes = request.data.get('notes', '')
        also_block = bool(request.data.get('block'))

        if not reported_user_id or not reason:
            return Response({'detail': 'reported_user and reason are required.'}, status=status.HTTP_400_BAD_REQUEST)

        valid_reasons = [choice[0] for choice in Report.REPORT_REASONS]
        if reason not in valid_reasons:
            return Response(
                {'detail': f'reason must be one of: {", ".join(valid_reasons)}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            reported_user = User.objects.get(id=reported_user_id)
        except User.DoesNotExist:
            return Response({'detail': 'Reported user not found.'}, status=status.HTTP_404_NOT_FOUND)

        if reported_user.id == request.user.id:
            return Response(
                {'detail': 'You cannot report yourself.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if conversation_id and not ConversationParticipant.objects.filter(
            user=request.user, conversation_id=conversation_id
        ).exists():
            return Response(
                {'detail': 'Conversation not found.'}, status=status.HTTP_404_NOT_FOUND
            )

        pending = Report.objects.filter(
            reporter=request.user,
            reported_user=reported_user,
            status='pending',
        ).first()
        if pending:
            return Response(
                {
                    'detail': 'You already have a pending report for this user.',
                    'report': ReportSerializer(pending).data,
                },
                status=status.HTTP_409_CONFLICT,
            )

        report = Report.objects.create(
            reporter=request.user,
            reported_user=reported_user,
            conversation_id=conversation_id,
            reason=reason,
            notes=notes[:2000],
        )

        if also_block:
            BlockedUser.objects.get_or_create(
                blocker=request.user,
                blocked=reported_user,
                defaults={'reason': f'Reported for {reason}'},
            )

        return Response(
            {**ReportSerializer(report).data, 'blocked': also_block},
            status=status.HTTP_201_CREATED,
        )


# ---------- Module 3: Messages ----------

class MessageListView(generics.ListAPIView):
    """`GET chats/<id>/messages/` — a chat's history.

    With `limit`, `before=<message id>` or `after=<message id>` the answer is
    one page, oldest first::

        {"results": [...], "has_more": true, "next_before": "<id>" | null}

    Without any of them: every visible message, newest first (as before).
    """

    serializer_class = MessageSerializer
    permission_classes = [permissions.IsAuthenticated]

    def _participant(self):
        if not hasattr(self, '_cached_participant'):
            try:
                self._cached_participant = ConversationParticipant.objects.select_related(
                    'conversation'
                ).get(user=self.request.user, conversation_id=self.kwargs.get("chat_id"))
            except ConversationParticipant.DoesNotExist:
                self._cached_participant = None
        return self._cached_participant

    def get_queryset(self):
        from .history import visible_messages

        participant = self._participant()
        if participant is None:
            return Message.objects.none()
        return visible_messages(participant).select_related('media', 'sender').prefetch_related(
            'reactions'
        )

    def list(self, request, *args, **kwargs):
        from django.core.exceptions import ValidationError as DjangoValidationError

        from .history import page, page_size_from

        params = request.query_params
        if not any(k in params for k in ('limit', 'before', 'after')):
            return super().list(request, *args, **kwargs)

        if self._participant() is None:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )
        qs = self.get_queryset()

        def anchor(key):
            raw = params.get(key)
            if not raw:
                return None
            try:
                return qs.get(id=raw)
            except (Message.DoesNotExist, ValueError, DjangoValidationError):
                return False

        before, after = anchor('before'), anchor('after')
        if before is False or after is False:
            return Response(
                {"detail": "Unknown message id for before/after."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        rows, has_more = page(
            qs, before=before, after=after, limit=page_size_from(params.get('limit'))
        )
        return Response(
            {
                "results": self.get_serializer(rows, many=True).data,
                "has_more": has_more,
                # Older pages are fetched with before=<oldest id shown>.
                "next_before": (
                    str(rows[0].id) if rows and has_more and after is None else None
                ),
            }
        )


class SharedMediaView(APIView):
    """`GET chats/<id>/media/` — what has been shared here, by kind, for the
    chat's "Media, links and docs" screen.

    Query params, all optional:

    * `kind`: `photos` / `videos` / `media` (both) / `docs` / `audio`
      (voice notes too) / `links` / `all` (every file kind; the default,
      and what this endpoint always returned).
    * `limit`: page size (default 50, at most 100).
    * `before`: a message id from the last page: the ones just older.
    * `counts`: `1` to have `counts` on a later page too; the first page
      (no `before`) always carries them.

    Answers `{kind, results (oldest first), has_more, next_before,
    counts?}`, each result a message with `shared_kind` (the tab it
    belongs on). Rules for what shows are in `chats/shared_media.py`.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        from .history import MAX_PAGE_SIZE
        from .history import visible_messages
        from .shared_media import KINDS, normalize_kind, shared_queryset

        try:
            participant = ConversationParticipant.objects.select_related(
                'conversation'
            ).get(user=request.user, conversation_id=chat_id)
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )

        params = request.query_params
        kind = normalize_kind(params.get('kind') or params.get('type'))
        if kind is None:
            return Response(
                {"detail": f"Unknown kind. Use one of: {', '.join(KINDS)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        limit = params.get('limit')
        if limit is None and not params.get('kind') and not params.get('before'):
            # A client from before paging asked for "everything": give it
            # as much as a page may hold rather than a short first page.
            limit = MAX_PAGE_SIZE

        return _shared_media_response(
            request, kind,
            listed=shared_queryset(participant, kind),
            visible=visible_messages(participant),
            limit=limit,
        )


def _shared_media_response(request, kind, *, listed, visible, limit):
    """One page of `listed` for a gallery; `visible` is what counts cover."""
    from django.core.exceptions import ValidationError as DjangoValidationError

    from .shared_media import kind_counts, shared_page

    params = request.query_params
    before = None
    if params.get('before'):
        try:
            before = listed.get(id=params['before'])
        except (Message.DoesNotExist, ValueError, DjangoValidationError):
            return Response(
                {"detail": "Unknown message id for before."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    rows, has_more = shared_page(listed, before=before, limit=limit)
    body = {
        "kind": kind,
        "results": _gallery_items(request, rows, kind),
        "has_more": has_more,
        # Older pages are fetched with before=<oldest id shown>.
        "next_before": str(rows[0].id) if rows and has_more else None,
    }
    if before is None or params.get('counts') in ('1', 'true'):
        body["counts"] = kind_counts(visible)
    return Response(body)


def _gallery_items(request, rows, kind):
    """`rows` as a gallery or viewer shows them: messages plus their tab,
    their chat's name and the links to draw them from."""
    from accounts.user_preferences import get_chat_title_for_user

    from .shared_media import add_view_links, shared_kind_of

    chats = Conversation.objects.in_bulk(
        {row.conversation_id for row in rows}
    )
    titles = {
        pk: get_chat_title_for_user(chat, request.user) for pk, chat in chats.items()
    }
    items = MessageSerializer(rows, many=True, context={"request": request}).data
    for row, data in zip(rows, items):
        data["shared_kind"] = shared_kind_of(row, kind)
        data["chat_id"] = str(row.conversation_id)
        data["chat_title"] = titles[row.conversation_id]
        add_view_links(data, row, request)
    return items


class MediaGalleryView(APIView):
    """`GET media/gallery/`: everything shared in all of this person's chats
    together, newest page first. Same params and answer as a chat's own
    `GET chats/<id>/media/`, except that `kind` defaults to `media` (photos
    and videos). Locked chats are left out.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .history import visible_everywhere
        from .shared_media import KINDS, gallery_queryset, normalize_kind

        params = request.query_params
        kind = normalize_kind(params.get('kind') or 'media')
        if kind is None:
            return Response(
                {"detail": f"Unknown kind. Use one of: {', '.join(KINDS)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return _shared_media_response(
            request, kind,
            listed=gallery_queryset(request.user, kind),
            visible=visible_everywhere(request.user),
            limit=params.get('limit'),
        )


class MessageMediaViewerView(APIView):
    """`GET messages/<id>/viewer/`: one photo or video, full screen, with the
    ones either side of it for swiping.

    Query params: `scope` is `chat` (default: swipe through this chat) or
    `all` (through every chat, as in `media/gallery/`); `kind` as in the
    gallery, default `media`.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, message_id):
        from .shared_media import (
            KINDS, gallery_queryset, neighbours, normalize_kind, shared_queryset,
        )

        params = request.query_params
        kind = normalize_kind(params.get('kind') or 'media')
        if kind is None:
            return Response(
                {"detail": f"Unknown kind. Use one of: {', '.join(KINDS)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        scope = params.get('scope') or 'chat'
        if scope not in ('chat', 'all'):
            return Response(
                {"detail": "scope must be chat or all."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if scope == 'all':
            listed = gallery_queryset(request.user, kind)
        else:
            participant = ConversationParticipant.objects.select_related(
                'conversation'
            ).filter(
                user=request.user,
                deleted_at__isnull=True,
                conversation__messages__id=message_id,
            ).first()
            listed = shared_queryset(participant, kind) if participant else Message.objects.none()
        message = listed.select_related('media', 'sender').filter(id=message_id).first()
        if message is None:
            return Response(
                {"detail": "Media not found."}, status=status.HTTP_404_NOT_FOUND
            )

        around = neighbours(listed, message)
        rows = [m for m in (message, around['older'], around['newer']) if m]
        items = dict(zip([m.id for m in rows], _gallery_items(request, rows, kind)))

        def item(m):
            return items[m.id] if m else None

        return Response({
            "item": item(message),
            "older": item(around['older']),
            "newer": item(around['newer']),
            "position": around['position'],
            "total": around['total'],
        })


class MessageThumbnailView(APIView):
    """`GET messages/<id>/thumbnail/`: a small picture of a photo or video.

    The preview the sender's app made or, for a photo sent without one, one
    made here the first time it's asked for. It stays after the file itself
    has left the server.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, message_id):
        import base64

        from .history import visible_messages
        from .media_retention import ensure_thumbnail

        participant = ConversationParticipant.objects.select_related(
            'conversation'
        ).filter(
            user=request.user,
            deleted_at__isnull=True,
            conversation__messages__id=message_id,
        ).first()
        msg = participant and visible_messages(participant).select_related(
            'media'
        ).filter(id=message_id).first()
        if not msg:
            return Response({"detail": "Message not found."}, status=status.HTTP_404_NOT_FOUND)
        if msg.cleared_for_me:
            return _media_cleared_response()
        thumbnail = ensure_thumbnail(msg)
        if not thumbnail:
            return Response(
                {"detail": "This message has no preview.", "code": "no_thumbnail"},
                status=status.HTTP_404_NOT_FOUND,
            )
        raw = base64.b64decode(thumbnail)
        mime = {b"\x89P": "image/png", b"RI": "image/webp"}.get(raw[:2], "image/jpeg")
        response = HttpResponse(raw, content_type=mime)
        response["Cache-Control"] = "private, max-age=604800"
        return response


class ChatSettingsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.select_related('conversation').get(
                user=request.user, conversation_id=chat_id
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        # Determine the other user in a direct chat to fetch block status
        is_blocked = False
        if participant.conversation.type == 'direct':
            other_participants = participant.conversation.participants.exclude(id=request.user.id)
            if other_participants.exists():
                other_user = other_participants.first()
                from accounts.models import BlockedUser
                is_blocked = BlockedUser.objects.filter(blocker=request.user, blocked=other_user).exists()

        from .chat_permissions import get_chat_permissions_display, normalize_permissions, update_chat_permissions
        from .chat_settings_flow import get_chat_settings_flow_data

        flow = get_chat_settings_flow_data(request.user, chat_id)

        data = {
            "chat_id": str(chat_id),
            "is_muted": participant.is_muted,
            "is_pinned": participant.is_pinned,
            "is_archived": participant.is_archived,
            "disappearing_duration": participant.conversation.disappearing_duration,
            "is_blocked": is_blocked,
            "permissions": get_chat_permissions_display(participant.conversation_id, request.user.id),
            "navigation": flow.get("sections") if flow else None,
        }
        return Response(data)

    def patch(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.select_related('conversation').get(
                user=request.user, conversation_id=chat_id
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        from .chat_permissions import (
            broadcast_chat_permissions_update,
            normalize_permissions,
            update_chat_permissions,
        )
        norm_perms = normalize_permissions(request.data)
        if norm_perms:
            update_chat_permissions(participant.conversation_id, request.user.id, request.data)
            broadcast_chat_permissions_update(participant.conversation_id, request.user.id)

        updated_fields = []
        if "is_muted" in request.data:
            participant.is_muted = bool(request.data["is_muted"])
            updated_fields.append("is_muted")
        if "is_pinned" in request.data:
            participant.is_pinned = bool(request.data["is_pinned"])
            updated_fields.append("is_pinned")
        if "is_archived" in request.data:
            participant.is_archived = bool(request.data["is_archived"])
            updated_fields.append("is_archived")
        if updated_fields:
            participant.save(update_fields=updated_fields)

        return self.get(request, chat_id)


class ChatPermissionsView(APIView):
    """
    GET   /api/chats/<chat_id>/permissions/  - View permissions, sheets, and chips
    POST  /api/chats/<chat_id>/permissions/  - Update permissions for this chat
    PATCH /api/chats/<chat_id>/permissions/  - Update permissions for this chat
    """
    permission_classes = [permissions.IsAuthenticated]

    def _get_participant(self, user, chat_id):
        try:
            return ConversationParticipant.objects.select_related("conversation").get(
                user=user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return None

    def get(self, request, chat_id):
        participant = self._get_participant(request.user, chat_id)
        if not participant:
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        from .chat_permissions import get_chat_connection_flow_data
        flow_data = get_chat_connection_flow_data(chat_id, request.user, request=request)
        return Response(flow_data)

    def patch(self, request, chat_id):
        participant = self._get_participant(request.user, chat_id)
        if not participant:
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        from .chat_permissions import (
            broadcast_chat_permissions_update,
            get_chat_connection_flow_data,
            update_chat_permissions,
        )
        update_chat_permissions(chat_id, request.user.id, request.data)
        broadcast_chat_permissions_update(chat_id, request.user.id)
        flow_data = get_chat_connection_flow_data(chat_id, request.user, request=request)
        return Response({
            "detail": "Chat permissions updated successfully.",
            **flow_data,
        })

    def post(self, request, chat_id):
        return self.patch(request, chat_id)


class ChatPermissionsAskView(APIView):
    """
    POST /api/chats/<chat_id>/permissions/ask/
    Body: { "permission": "calls" | "media" }
    Implements the 'Ask' button shown in Image 2.
    Records that the current user asked Kabir to allow calls/media.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.select_related("conversation").get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        perm_type = request.data.get("permission", "calls")
        from .chat_permissions import record_permission_request, get_chat_connection_flow_data
        outcome, retry_after = record_permission_request(chat_id, request.user.id, perm_type)

        if outcome == "invalid":
            return Response(
                {"detail": "permission must be 'calls', 'video_calls' or 'media'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if outcome == "too_soon":
            hours = max(1, round((retry_after or 0) / 3600))
            return Response(
                {
                    "detail": f"You asked recently. Try again in about {hours} h.",
                    "status": "too_soon",
                    "retry_after": retry_after,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        other = participant.conversation.participants.exclude(id=request.user.id).first()
        other_name = (getattr(other, "first_name", "") or getattr(other, "display_name", "") or getattr(other, "username", "recipient")) if other else "recipient"

        # Announced in the chat only when it is a new request: asking again
        # while one is open (or already allowed) adds nothing to the thread.
        if outcome == "requested":
            from .models import Message
            from .utils import broadcast_chat_message
            sys_content = f"Permission requested for {perm_type}."
            try:
                sys_msg = Message.objects.create(
                    conversation=participant.conversation,
                    sender=request.user,
                    content=sys_content,
                    message_type="system",
                )
                broadcast_chat_message(chat_id, sys_msg)
            except Exception:
                pass

        detail = {
            "requested": f"Request sent to {other_name}. They decide what to allow.",
            "already_requested": f"Already asked {other_name}. Waiting for their answer.",
            "already_allowed": f"{other_name} already allows this.",
        }[outcome]
        flow_data = get_chat_connection_flow_data(chat_id, request.user, request=request)
        return Response({
            "chat_id": str(chat_id),
            "detail": detail,
            "permission": perm_type,
            "status": outcome,
            **flow_data,
        })


class ChatPermissionsDeclineView(APIView):
    """
    POST /api/chats/<chat_id>/permissions/decline/
    Body: { "permission": "calls" | "media" }
    "Not now" on the other person's request: closes it without changing any
    switch, so it isn't shown again. They are not notified.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        if not ConversationParticipant.objects.filter(
            user=request.user, conversation_id=chat_id, deleted_at__isnull=True
        ).exists():
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        from .chat_permissions import decline_permission_request, get_chat_connection_flow_data
        perm_type = request.data.get("permission", "calls")
        if not decline_permission_request(chat_id, request.user.id, perm_type):
            return Response(
                {"detail": "permission must be 'calls', 'video_calls' or 'media'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        flow_data = get_chat_connection_flow_data(chat_id, request.user, request=request)
        return Response({
            "chat_id": str(chat_id),
            "permission": perm_type,
            "status": "declined",
            **flow_data,
        })


class ChatPermissionsSetupView(APIView):
    """
    POST /api/chats/<chat_id>/permissions/setup/
    Implements the bottom sheet actions from Image 1:
    - 'Keep messages only': calls=False, media=False
    - 'Allow selected': sets calls/media choices
    - 'Decide later': leaves current choices, completes setup modal
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.select_related("conversation").get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        action = request.data.get("action")
        calls_enabled = request.data.get("calls_enabled") if "calls_enabled" in request.data else request.data.get("calls")
        video_calls_enabled = (
            request.data.get("video_calls_enabled")
            if "video_calls_enabled" in request.data
            else request.data.get("video_calls")
        )
        media_enabled = request.data.get("media_enabled") if "media_enabled" in request.data else request.data.get("media")

        from .chat_permissions import complete_chat_permission_setup, get_chat_connection_flow_data
        complete_chat_permission_setup(
            chat_id,
            request.user.id,
            action=action,
            calls_enabled=calls_enabled,
            video_calls_enabled=video_calls_enabled,
            media_enabled=media_enabled,
        )

        flow_data = get_chat_connection_flow_data(chat_id, request.user, request=request)
        return Response({
            "chat_id": str(chat_id),
            "detail": "Connection permissions configured successfully.",
            "action": action,
            **flow_data,
        })


class ChatRecipientProfileCardView(APIView):
    """
    GET /api/chats/<chat_id>/profile-card/
    GET /api/chats/<chat_id>/contact-info/
    Returns the Profile Card modal shown in Image 3:
    - Avatar image
    - Name: 'Kabir Mehta'
    - Handle: '@kabir.m'
    - Occupation: 'PRODUCT DESIGNER'
    - Location: '📍 Pune'
    - Quote: '“Sketching interfaces between chai breaks.”'
    - Action buttons: 'Chat', 'Share'
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.select_related("conversation").get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        if participant.conversation.type != "direct":
            return Response({"detail": "Profile card is only supported in direct chats."}, status=status.HTTP_400_BAD_REQUEST)

        other = participant.conversation.participants.exclude(id=request.user.id).first()
        if not other:
            return Response({"detail": "Recipient not found."}, status=status.HTTP_404_NOT_FOUND)

        from .chat_permissions import get_recipient_profile_card
        data = get_recipient_profile_card(other, requesting_user=request.user, conversation_id=chat_id, request=request)
        return Response(data)

def guard_message_send(request, conversation):
    """Shared abuse checks for every outbound-message path. Returns a Response on failure."""
    from .utils import check_message_flood, check_send_permission

    allowed, retry_after = check_message_flood(request.user)
    if not allowed:
        response = Response(
            {"detail": "You are sending messages too quickly.", "retry_after": retry_after},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )
        response["Retry-After"] = str(retry_after)
        return response

    permitted, detail = check_send_permission(request.user, conversation)
    if not permitted:
        return Response({"detail": detail}, status=status.HTTP_403_FORBIDDEN)

    return None


_SEND_PENDING = "__pending__"
# How long a client_id is remembered. Longer than any client retry window
# (including an app that queued a send offline and came back hours later).
_SEND_IDEMPOTENCY_TTL = 60 * 60 * 24


def _await_idempotent_send(idem_key, wait_seconds=2.0, step=0.1):
    """The message an earlier copy of this send saved, or None if that copy
    is still in flight after [wait_seconds] (or its row is gone)."""
    deadline = time.monotonic() + wait_seconds
    while True:
        value = cache.get(idem_key)
        if value and value != _SEND_PENDING:
            return Message.objects.filter(id=value).first()
        if value is None:
            # The first copy failed and released the key.
            return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(step)


# Message types that carry the chat they were made in (votes, a sealed
# capsule, a call's log) and so are never passed on to another chat.
_NOT_FORWARDABLE = frozenset({"poll", "capsule", "call"})
_FILE_TYPES = frozenset({"image", "video", "document", "audio", "voice"})


def _forward_source(user, message_id):
    """The message [user] asked to forward, or an error Response.

    Only a message from a chat they are in (and haven't cleared it from)
    can be forwarded: otherwise any id would copy another conversation's
    content, or its file, into a chat of theirs.
    """
    from .models import MessageClearance

    source = (
        Message.objects.select_related("media")
        .filter(id=message_id)
        # Deleted for them: gone from their history, so not theirs to pass on.
        .exclude(
            id__in=MessageClearance.objects.filter(
                user=user, message_hidden=True
            ).values("message_id")
        )
        .first()
    )
    visible = source is not None and ConversationParticipant.objects.filter(
        user=user, conversation_id=source.conversation_id
    ).exists()
    if not visible:
        return None, Response(
            {"forwarded_from_id": "That message can't be forwarded."},
            status=status.HTTP_404_NOT_FOUND,
        )
    if source.message_type in _NOT_FORWARDABLE:
        return None, Response(
            {"forwarded_from_id": "This kind of message can't be forwarded."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if source.message_type in _FILE_TYPES and not source.has_stored_attachment:
        return None, Response(
            {"forwarded_from_id": "That file is no longer on the server."},
            status=status.HTTP_410_GONE,
        )
    return source, None


def _forwarded_fields(source, payload):
    """What a forward of [source] is made of.

    Text keeps what the client sent: for an encrypted original that is the
    only readable copy, and the client re-encrypts it for the new chat. With
    nothing sent, a plain original's words are used. Everything else is
    copied whole: its type, its payload (a caption, or the card / place /
    pop JSON in `content`) and its file. The file is shared, not duplicated:
    retention keeps a stored file while any message still names it.
    """
    if source.message_type == "text":
        if payload["content"] or payload["ciphertext"]:
            return {}
        if source.is_encrypted:
            return None
        return {"content": source.content}
    content = source.content
    if source.message_type == "location":
        from .live_location import without_live
        content = without_live(content)
    return {
        "message_type": source.message_type,
        "content": content,
        "ciphertext": "",
        "is_encrypted": False,
        "encryption_version": 0,
        "sender_device_id": "",
        "attachment": source.attachment.name if source.attachment else None,
        "attachment_name": source.attachment_name,
        "attachment_mime_type": source.attachment_mime_type,
        "attachment_size": source.attachment_size,
        "attachment_thumbnail": source.attachment_thumbnail,
        "attachment_duration_seconds": source.attachment_duration_seconds,
        "attachment_waveform": source.attachment_waveform,
        "media_id": source.media_id,
    }


def _send_response(request, msg, client_id, http_status):
    data = dict(MessageSerializer(msg, context={"request": request}).data)
    if client_id:
        data["client_id"] = client_id
    return Response(data, status=http_status)


class SendMessageView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.select_related(
                "conversation"
            ).get(user=request.user, conversation_id=chat_id)
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN
            )

        blocked_response = guard_message_send(request, participant.conversation)
        if blocked_response:
            return blocked_response

        serializer = SendMessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        client_id = payload.get("client_id") or ""

        # A reply may only quote a message of this same chat: an id from
        # elsewhere would leak another conversation's text into the quote.
        reply_to = None
        if payload.get("reply_to"):
            reply_to = (
                Message.objects.filter(id=payload["reply_to"], conversation_id=chat_id)
                .select_related("sender")
                .first()
            )
            if reply_to is None:
                return Response(
                    {"reply_to": "That message isn't in this chat."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        forwarded = {}
        if payload.get("forwarded_from_id"):
            source, error = _forward_source(request.user, payload["forwarded_from_id"])
            if error is not None:
                return error
            forwarded = _forwarded_fields(source, payload)
            if forwarded is None:
                return Response(
                    {"content": "Send the text of an encrypted message you forward."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if forwarded.get("message_type") in _FILE_TYPES:
                from .chat_permissions import check_chat_media_permission
                allowed, why = check_chat_media_permission(chat_id, request.user.id)
                if not allowed:
                    return Response({"detail": why}, status=status.HTTP_403_FORBIDDEN)
            # Photos and videos forwarded together: one album on every side,
            # as if picked together (see chats/albums.py).
            if forwarded.get("message_type") in ("image", "video"):
                from .albums import album_fields
                forwarded.update(album_fields(request.data))

        # Written about an Exi Help post. A message quotes one thing, so a
        # reply (or a forward) keeps its own quote.
        community_post = None
        if reply_to is None and not forwarded:
            from .community_posts import tag_for_message
            community_post = tag_for_message(
                payload.get("community_post"), participant.conversation
            )

        # --- Idempotency -----------------------------------------------------
        # Phones on flaky networks retry. Without this every retry is a new
        # row and the other person sees the message twice. The key is claimed
        # atomically (cache.add) *before* the row is written, so even two
        # copies of one request racing each other produce a single message.
        idem_key = (
            f"msg-send:{request.user.id}:{chat_id}:{client_id}" if client_id else None
        )
        if idem_key and not cache.add(idem_key, _SEND_PENDING, _SEND_IDEMPOTENCY_TTL):
            existing = _await_idempotent_send(idem_key)
            if existing is not None:
                return _send_response(request, existing, client_id, status.HTTP_200_OK)
            # The first copy is still being written; the client retries.
            return Response(
                {"detail": "This message is already being sent.", "retryable": True},
                status=status.HTTP_409_CONFLICT,
            )

        try:
            with transaction.atomic():
                fields = {
                    "content": payload["content"],
                    "ciphertext": payload["ciphertext"],
                    "is_encrypted": payload["is_encrypted"],
                    "encryption_version": payload["encryption_version"],
                    "sender_device_id": payload.get("sender_device_id") or "",
                    **forwarded,
                }
                msg = Message.objects.create(
                    conversation_id=chat_id,
                    sender=request.user,
                    **fields,
                    forwarded_from_id=payload.get("forwarded_from_id"),
                    reply_to=reply_to,
                    community_post=community_post,
                    scheduled_for=payload.get("scheduled_for"),
                    is_scheduled=bool(payload.get("scheduled_for")),
                    status='scheduled' if bool(payload.get("scheduled_for")) else 'sent',
                )
                if not msg.is_scheduled:
                    Conversation.objects.filter(id=chat_id).update(updated_at=timezone.now())
                    ConversationParticipant.objects.filter(conversation_id=chat_id).exclude(
                        user=request.user
                    ).update(unread_count=F("unread_count") + 1, deleted_at=None)
        except Exception:
            # Nothing was saved: free the key so a retry can go through.
            if idem_key:
                cache.delete(idem_key)
            raise

        if idem_key:
            cache.set(idem_key, str(msg.id), _SEND_IDEMPOTENCY_TTL)

        # The message is saved, so the send has succeeded. Fan-out (sockets,
        # inbox, push) is best effort inside broadcast_chat_message and can
        # no longer turn a delivered message into a 500.
        if not msg.is_scheduled:
            broadcast_chat_message(chat_id, msg, client_id=client_id)

        return _send_response(request, msg, client_id, status.HTTP_201_CREATED)


class SendMediaMessageView(APIView):
    """Upload an image, video, document, audio file, or voice note."""

    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.select_related(
                "conversation"
            ).get(
                user=request.user,
                conversation_id=chat_id,
                deleted_at__isnull=True,
            )
        except ConversationParticipant.DoesNotExist:
            return Response(
                {"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN
            )

        blocked_response = guard_message_send(request, participant.conversation)
        if blocked_response:
            return blocked_response

        from .chat_permissions import check_chat_media_permission
        media_allowed, media_err = check_chat_media_permission(chat_id, request.user.id)
        if not media_allowed:
            return Response({"detail": media_err}, status=status.HTTP_403_FORBIDDEN)

        serializer = MediaMessageUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        uploaded_file = serializer.validated_data["file"]
        album = album_fields(request.data)

        msg = Message.objects.create(
            conversation_id=chat_id,
            sender=request.user,
            content=serializer.validated_data.get("caption", ""),
            message_type=serializer.validated_data["media_type"],
            attachment=uploaded_file,
            attachment_name=uploaded_file.name,
            attachment_mime_type=serializer.validated_data.get("mime_type")
            or uploaded_file.content_type
            or "",
            attachment_size=uploaded_file.size,
            attachment_thumbnail=serializer.validated_data.get("thumbnail", ""),
            **MediaMessageUploadSerializer.audio_fields(
                serializer.validated_data, serializer.validated_data["media_type"]
            ),
            **album,
        )
        Conversation.objects.filter(id=chat_id).update(updated_at=timezone.now())
        ConversationParticipant.objects.filter(conversation_id=chat_id).exclude(
            user=request.user
        ).update(unread_count=F("unread_count") + 1, deleted_at=None)

        broadcast_chat_message(chat_id, msg)
        return Response(
            MessageSerializer(msg, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class ChatAttachmentMenuView(APIView):
    """
    GET /api/chats/<chat_id>/attachments/menu/
    Returns the Attachment Menu configuration for the 7 actions:
    1. Camera (Live capture photo/video)
    2. Photos (Device gallery media)
    3. Documents (PDFs, docs, spreadsheets, files)
    4. Contacts (Contact cards)
    5. Location (GPS coordinates & live location)
    6. Time Capsule (Scheduled locked messages with future reveal)
    7. EXI Pop (Interactive surprise pop with special effects)
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        try:
            participant = ConversationParticipant.objects.select_related("conversation").get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        from .chat_permissions import check_chat_media_permission, check_chat_message_permission, get_chat_permissions_display
        media_allowed, _ = check_chat_media_permission(chat_id, request.user.id)
        messages_allowed, _ = check_chat_message_permission(chat_id, request.user.id)
        perms_display = get_chat_permissions_display(chat_id, request.user.id)

        menu_items = [
            {
                "id": "camera",
                "title": "Camera",
                "description": "Capture a live photo or record a video",
                "icon": "camera",
                "category": "media",
                "supported_media": ["image", "video"],
                "is_enabled": media_allowed,
                "action_endpoint": f"/api/chats/{chat_id}/attachments/send/",
            },
            {
                "id": "photos",
                "title": "Photos & Videos",
                "description": "Share photos or videos from device gallery",
                "icon": "photo",
                "category": "media",
                "supported_media": ["image", "video"],
                "is_enabled": media_allowed,
                "action_endpoint": f"/api/chats/{chat_id}/attachments/send/",
            },
            {
                "id": "video",
                "title": "Video",
                "description": "Share a video from device gallery",
                "icon": "video",
                "category": "media",
                "supported_media": ["video"],
                "is_enabled": media_allowed,
                "action_endpoint": f"/api/chats/{chat_id}/attachments/send/",
            },
            {
                "id": "documents",
                "title": "Documents",
                "description": "Share PDFs, documents, spreadsheets, and files",
                "icon": "document",
                "category": "media",
                "supported_media": ["document"],
                "is_enabled": media_allowed,
                "action_endpoint": f"/api/chats/{chat_id}/attachments/send/",
            },
            {
                "id": "contacts",
                "title": "Contacts",
                "description": "Share a contact card with name, phone, or EXI ID",
                "icon": "contact",
                "category": "structured",
                "is_enabled": messages_allowed,
                "action_endpoint": f"/api/chats/{chat_id}/attachments/contact/",
            },
            {
                "id": "location",
                "title": "Location",
                "description": "Share your current or live GPS coordinates",
                "icon": "location",
                "category": "structured",
                "is_enabled": messages_allowed,
                "action_endpoint": f"/api/chats/{chat_id}/attachments/location/",
            },
            {
                "id": "time_capsule",
                "path": "Path A: Time Capsule",
                "title": "Time Capsule & Secret Letter",
                "description": "Schedule a locked message or secret letter with future reveal & passcode protection",
                "icon": "time_capsule",
                "category": "interactive",
                "is_enabled": messages_allowed,
                "supported_types": ["time_capsule", "secret_letter"],
                "occasions": ["birthday", "future_you", "milestone", "secret"],
                "unlock_presets": ["tomorrow", "one_week", "one_month", "custom"],
                "reveal_styles": ["animated", "classic"],
                "letter_themes": ["classic", "love", "birthday", "modern"],
                "supports_passcode": True,
                "supports_memories": True,
                "action_button": "Seal & Deliver",
                "preview_endpoint": f"/api/chats/{chat_id}/attachments/time-capsule/preview/",
                "action_endpoint": f"/api/chats/{chat_id}/attachments/time-capsule/",
                "seal_endpoint": f"/api/chats/{chat_id}/attachments/time-capsule/seal/",
            },
            {
                "id": "secret_letter",
                "path": "Path B: Secret Letter",
                "title": "Secret Letter",
                "description": "Send a passcode-protected sealed letter with themed stationery and future reveal",
                "icon": "mail",
                "category": "interactive",
                "is_enabled": messages_allowed,
                "supported_types": ["secret_letter", "letter"],
                "letter_themes": ["classic", "love", "birthday", "modern"],
                "letter_theme_options": [
                    {"id": "classic", "name": "Classic Parchment", "paper_texture": "parchment", "seal_color": "#C59B27", "font_family": "serif"},
                    {"id": "love", "name": "Love Letter", "paper_texture": "rose_linen", "seal_color": "#D90429", "font_family": "cursive"},
                    {"id": "birthday", "name": "Birthday Letter", "paper_texture": "confetti_ivory", "seal_color": "#7209B7", "font_family": "decorative"},
                    {"id": "modern", "name": "Modern Minimalist", "paper_texture": "matte_smooth", "seal_color": "#495057", "font_family": "sans-serif"},
                ],
                "occasions": ["birthday", "future_you", "milestone", "secret"],
                "unlock_presets": ["tomorrow", "one_week", "one_month", "custom"],
                "supports_passcode": True,
                "supports_memories": True,
                "action_button": "Seal & Send Letter",
                "preview_endpoint": f"/api/chats/{chat_id}/attachments/secret-letter/preview/",
                "action_endpoint": f"/api/chats/{chat_id}/attachments/secret-letter/",
                "seal_endpoint": f"/api/chats/{chat_id}/attachments/secret-letter/seal/",
            },
            {
                "id": "exi_pop",
                "title": "EXI Pop",
                "description": "Send an interactive surprise pop with burst animation",
                "icon": "sparkles",
                "category": "interactive",
                "is_enabled": messages_allowed,
                "pop_types": list(POP_TYPE_IDS),
                "pops": exi_pop_catalogue(),
                "pop_categories": [{"id": c, "name": n} for c, n in EXI_POP_CATEGORIES],
                "intensities": [{"id": i, "name": n} for i, n in EXI_POP_INTENSITIES],
                "action_endpoint": f"/api/chats/{chat_id}/attachments/exi-pop/",
                # GIFs and animated reactions; send one with its `media_id`.
                "media_endpoint": "/api/pops/media/",
            },
            {
                "id": "poll",
                "title": "Poll",
                "description": "Create a group poll with multiple choices and live votes",
                "icon": "poll",
                "category": "interactive",
                "is_enabled": messages_allowed,
                "action_endpoint": f"/api/chats/{chat_id}/polls/",
            },
            {
                "id": "business",
                "title": "Business",
                "description": "Share and recommend a business card to this chat",
                "icon": "storefront",
                "category": "structured",
                "is_enabled": messages_allowed,
                "action_endpoint": f"/api/chats/{chat_id}/attachments/business/",
            },
        ]

        return Response({
            "chat_id": str(chat_id),
            "conversation_type": participant.conversation.type,
            "attachment_menu": menu_items,
            "menu": menu_items,
            "permissions": perms_display,
        })


class ChatAttachmentSendView(APIView):
    """
    POST /api/chats/<chat_id>/attachments/send/
    POST /api/chats/<chat_id>/attachments/
    Unified Attachment API executing:
    Save and validate -> Create message -> Deliver via WebSocket
    Handles all 7 options from the attachment menu:
    Camera, Photos, Documents, Contacts, Location, Time Capsule, EXI Pop.
    """
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request, chat_id):
        import json
        try:
            participant = ConversationParticipant.objects.select_related("conversation").get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        blocked_response = guard_message_send(request, participant.conversation)
        if blocked_response:
            return blocked_response

        # Determine attachment type
        att_type = (request.data.get("attachment_type") or request.data.get("type") or "").strip().lower()

        # If not explicitly specified, deduce from payload keys
        if not att_type:
            if "latitude" in request.data or "location" in request.data:
                att_type = "location"
            elif "contact" in request.data or ("name" in request.data and ("phone" in request.data or "exi_id" in request.data or "email" in request.data)):
                att_type = "contacts"
            elif "unlock_at" in request.data or "time_capsule" in request.data:
                att_type = "time_capsule"
            elif "pop_type" in request.data or "exi_pop" in request.data:
                att_type = "exi_pop"
            elif "question" in request.data or "options" in request.data or "poll" in request.data:
                att_type = "poll"
            elif "business_id" in request.data or "business_exi_id" in request.data or "business_name" in request.data or "business" in request.data:
                att_type = "business"
            elif "file" in request.FILES or "file" in request.data:
                uploaded = request.FILES.get("file") or request.data.get("file")
                mime = resolved_mime_type(uploaded)
                if mime.startswith("audio/"):
                    att_type = "audio"
                elif mime.startswith(("application/", "text/")):
                    att_type = "documents"
                else:
                    att_type = "photos"
            else:
                return Response(
                    {"detail": "attachment_type is required: camera, photos, documents, contacts, location, time_capsule, exi_pop, poll, or business."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        from .chat_permissions import check_chat_media_permission, check_chat_message_permission

        # 1. Camera / Photos / Documents
        if att_type in ("camera", "photos", "photo", "documents", "document", "media", "audio", "voice", "voice_note"):
            media_allowed, media_err = check_chat_media_permission(chat_id, request.user.id)
            if not media_allowed:
                return Response({"detail": media_err}, status=status.HTTP_403_FORBIDDEN)

            uploaded_file = request.FILES.get("file") or request.data.get("file")
            if not uploaded_file:
                return Response({"detail": "A file is required for media attachments."}, status=status.HTTP_400_BAD_REQUEST)

            caption = request.data.get("caption", "")
            # Named, not only declared: a gallery video sent as
            # `octet-stream` is still a video, not a document.
            mime = resolved_mime_type(uploaded_file)
            from .media_retention import ThumbnailError, clean_thumbnail
            try:
                thumbnail = clean_thumbnail(request.data.get("thumbnail"))
            except ThumbnailError as e:
                return Response({"thumbnail": [str(e)]}, status=status.HTTP_400_BAD_REQUEST)

            # Audio used to fall through to "image", so a voice note arrived
            # as a broken photo.
            if att_type in ("documents", "document") or mime.startswith(("application/", "text/")):
                media_type = "document"
            elif mime.startswith("video/"):
                media_type = "video"
            elif mime.startswith("audio/") or att_type in ("audio", "voice", "voice_note"):
                media_type = "voice" if att_type in ("voice", "voice_note") else "audio"
            elif mime.startswith("image/") or att_type in ("camera", "photos", "photo"):
                media_type = "image"
            else:
                media_type = "document"

            # Same ceilings as the direct upload: this route is also the
            # client's fallback when that one refuses a file, so without
            # them an oversized video would just come in the other door.
            limit = MEDIA_MAX_FILE_SIZES.get(media_type)
            if limit and uploaded_file.size > limit:
                return Response(
                    {"file": [f"{media_type.title()} files must be {limit // (1024 * 1024)} MB or smaller."]},
                    status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                )

            # A video's (or audio's) length, so the bubble shows it before
            # anything is downloaded. Bad values are dropped, not fatal.
            duration_fields = {}
            if media_type in ("video", "audio", "voice"):
                try:
                    seconds = float(request.data.get("duration_seconds"))
                except (TypeError, ValueError):
                    seconds = None
                if seconds is not None and 0 <= seconds <= AUDIO_MAX_DURATION_SECONDS:
                    duration_fields["attachment_duration_seconds"] = int(round(seconds))

            # Photos picked together keep their album (see chats/albums.py).
            album = album_fields(request.data)

            msg = Message.objects.create(
                conversation_id=chat_id,
                sender=request.user,
                content=caption,
                message_type=media_type,
                attachment=uploaded_file,
                attachment_name=uploaded_file.name,
                attachment_mime_type=mime,
                attachment_size=uploaded_file.size,
                attachment_thumbnail=thumbnail,
                status="sent",
                **duration_fields,
                **album,
            )

        # 2. Contacts
        elif att_type in ("contacts", "contact"):
            msg_allowed, msg_err = check_chat_message_permission(chat_id, request.user.id)
            if not msg_allowed:
                return Response({"detail": msg_err}, status=status.HTTP_403_FORBIDDEN)

            raw_c = request.data.get("contact") or request.data
            ser = ContactAttachmentSerializer(data=raw_c)
            ser.is_valid(raise_exception=True)
            cdata = ser.validated_data

            phone = cdata.get("phone", "")
            exi_id = cdata.get("exi_id", "")
            matched_user = None
            if phone:
                matched_user = User.objects.filter(phone=phone).first()
            if not matched_user and exi_id:
                matched_user = User.objects.filter(exi_id=exi_id).first()

            is_on_exi = bool(matched_user) or cdata.get("is_on_exi", True)
            avatar_url = cdata.get("avatar_url", "")
            if not avatar_url and matched_user and getattr(matched_user, "profile_photo", None):
                try:
                    avatar_url = request.build_absolute_uri(matched_user.profile_photo.url)
                except Exception:
                    pass

            req_status = request.data.get("status")
            msg_status = "failed" if req_status == "failed" else "sent"

            msg = Message.objects.create(
                conversation_id=chat_id,
                sender=request.user,
                content=json.dumps({
                    "attachment_type": "contact",
                    "name": cdata["name"],
                    "role": cdata.get("role") or cdata.get("title") or "",
                    "phone": phone,
                    "phone_type": cdata.get("phone_type") or "Landline",
                    "country": cdata.get("country") or "India",
                    "exi_id": exi_id or (matched_user.exi_id if matched_user else ""),
                    "email": cdata.get("email", ""),
                    "organization": cdata.get("organization", ""),
                    "avatar_url": avatar_url,
                    "is_verified": cdata.get("is_verified", True),
                    "is_on_exi": is_on_exi,
                    "notes": cdata.get("notes", ""),
                    "vcard_raw": cdata.get("vcard_raw", ""),
                }),
                message_type="contact",
                status=msg_status,
            )

        # 3. Location
        elif att_type in ("location", "geo"):
            msg_allowed, msg_err = check_chat_message_permission(chat_id, request.user.id)
            if not msg_allowed:
                return Response({"detail": msg_err}, status=status.HTTP_403_FORBIDDEN)

            raw_loc = request.data.get("location") or request.data
            ser = LocationAttachmentSerializer(data=raw_loc)
            ser.is_valid(raise_exception=True)
            ldata = ser.validated_data

            msg = Message.objects.create(
                conversation_id=chat_id,
                sender=request.user,
                content=json.dumps({
                    "attachment_type": "location",
                    "latitude": ldata["latitude"],
                    "longitude": ldata["longitude"],
                    "name": ldata.get("name", ""),
                    "address": ldata.get("address", ""),
                    "is_live": ldata.get("is_live", False),
                    "live_duration_minutes": ldata.get("live_duration_minutes", 0),
                    "shared_at": timezone.now().isoformat(),
                }),
                message_type="location",
                status="sent",
            )

        # 4. Time Capsule & Secret Letter
        elif att_type in ("time_capsule", "capsule", "secret_letter", "letter"):
            msg_allowed, msg_err = check_chat_message_permission(chat_id, request.user.id)
            if not msg_allowed:
                return Response({"detail": msg_err}, status=status.HTTP_403_FORBIDDEN)

            raw_tc = request.data.get("time_capsule") or request.data.get("secret_letter") or request.data
            ser = TimeCapsuleAttachmentSerializer(data=raw_tc)
            ser.is_valid(raise_exception=True)
            tc_data = ser.validated_data

            unlock_at = tc_data["unlock_at"]
            capsule_type = "secret_letter" if att_type in ("secret_letter", "letter") else tc_data.get("capsule_type", "time_capsule")
            if tc_data.get("capsule_type") in ("secret_letter", "letter"):
                capsule_type = "secret_letter"

            passcode = (tc_data.get("passcode") or "").strip()
            secret_note = tc_data.get("content") or tc_data.get("note") or tc_data.get("secret_content") or ""
            # The photo, voice note and video, by the media ids of their
            # uploads: checked as the sender's own and in storage before
            # anything is saved. See chats/capsule_memories.py.
            from .capsule_memories import seal_memories
            sealed_memories = seal_memories(request.user, tc_data.get("memories") or [])

            msg = Message.objects.create(
                conversation_id=chat_id,
                sender=request.user,
                content=json.dumps({
                    "attachment_type": "time_capsule",
                    "capsule_type": capsule_type,
                    "title": tc_data.get("title") or ("Secret Letter" if capsule_type == "secret_letter" else "Time Capsule"),
                    "occasion": tc_data.get("occasion", "secret"),
                    "secret_content": secret_note,
                    "note": secret_note,
                    "memories": sealed_memories,
                    "unlock_preset": tc_data.get("unlock_preset", "custom"),
                    "reveal_style": tc_data.get("reveal_style", "animated"),
                    "letter_theme": tc_data.get("letter_theme", "classic"),
                    "theme_details": LETTER_THEME_CONFIG.get(tc_data.get("letter_theme", "classic"), LETTER_THEME_CONFIG["classic"]) if capsule_type == "secret_letter" else None,
                    "passcode": passcode,
                    "has_passcode": bool(passcode),
                    "passcode_hint": tc_data.get("passcode_hint", ""),
                    "lock_hint": tc_data.get("lock_hint", ""),
                    "theme": tc_data.get("theme", "golden"),
                    "unlock_at": unlock_at.isoformat(),
                    "sealed_at": timezone.now().isoformat(),
                    "is_unlocked": False,
                    "is_opened": False,
                }),
                message_type="capsule",
                scheduled_for=unlock_at,
                is_scheduled=True,
                status="scheduled",
            )

        # 5. EXI Pop
        elif att_type in ("exi_pop", "pop"):
            msg_allowed, msg_err = check_chat_message_permission(chat_id, request.user.id)
            if not msg_allowed:
                return Response({"detail": msg_err}, status=status.HTTP_403_FORBIDDEN)

            raw_pop = request.data.get("exi_pop") or request.data
            ser = ExiPopAttachmentSerializer(data=raw_pop)
            ser.is_valid(raise_exception=True)
            pop_data = ser.validated_data

            msg = Message.objects.create(
                conversation_id=chat_id,
                sender=request.user,
                content=json.dumps(pop_content(pop_data, timezone.now().isoformat())),
                message_type="exi_pop",
                status="sent",
            )

        # 6. Group Chat Poll
        elif att_type in ("poll", "polls"):
            msg_allowed, msg_err = check_chat_message_permission(chat_id, request.user.id)
            if not msg_allowed:
                return Response({"detail": msg_err}, status=status.HTTP_403_FORBIDDEN)

            raw_poll = request.data.get("poll") or request.data
            ser = PollCreateSerializer(data=raw_poll)
            ser.is_valid(raise_exception=True)
            pdata = ser.validated_data

            import uuid
            options_list = []
            for idx, opt_text in enumerate(pdata["options"], start=1):
                options_list.append({
                    "id": f"opt-{idx}-{uuid.uuid4().hex[:6]}",
                    "text": opt_text,
                    "voter_ids": [],
                })

            expires_at = pdata.get("expires_at")
            poll_content = {
                "attachment_type": "poll",
                "question": pdata["question"],
                "options": options_list,
                "allow_multiple_answers": pdata.get("allow_multiple_answers", False),
                "is_anonymous": pdata.get("is_anonymous", False),
                "is_closed": False,
                "expires_at": expires_at.isoformat() if expires_at else None,
                "created_at": timezone.now().isoformat(),
                "created_by": request.user.id,
            }

            msg = Message.objects.create(
                conversation_id=chat_id,
                sender=request.user,
                content=json.dumps(poll_content),
                message_type="poll",
                status="sent",
            )

        # 7. Business Card / Recommendation
        elif att_type in ("business", "business_card"):
            msg_allowed, msg_err = check_chat_message_permission(chat_id, request.user.id)
            if not msg_allowed:
                return Response({"detail": msg_err}, status=status.HTTP_403_FORBIDDEN)

            raw_b = request.data.get("business") or request.data
            biz_id = raw_b.get("business_id")
            biz_exi_id = raw_b.get("business_exi_id")

            biz_user = None
            if biz_id:
                biz_user = User.objects.filter(id=biz_id).first()
            if not biz_user and biz_exi_id:
                biz_user = User.objects.filter(exi_id=biz_exi_id).first()

            from accounts.business_card import shows_seal
            from accounts.user_preferences import get_section_preferences, update_section_preferences
            biz_prefs = {}
            if biz_user:
                biz_prefs = get_section_preferences(biz_user.id, "business") or {}
                biz_prefs["recommendation_count"] = biz_prefs.get("recommendation_count", 0) + 1
                update_section_preferences(biz_user.id, "business", biz_prefs)

            biz_name = (biz_user.business_name if biz_user and biz_user.business_name else None) or raw_b.get("business_name") or (biz_user.username if biz_user else "Business")
            biz_addr = (biz_user.business_address if biz_user else None) or raw_b.get("address", "")
            biz_web = (biz_user.business_website if biz_user else None) or raw_b.get("website", "")
            categories = biz_prefs.get("categories", []) or ([raw_b.get("category")] if raw_b.get("category") else ["General"])

            avatar_url = raw_b.get("avatar_url", "")
            if not avatar_url and biz_user and getattr(biz_user, "profile_photo", None):
                try:
                    avatar_url = request.build_absolute_uri(biz_user.profile_photo.url)
                except Exception:
                    pass

            share_ident = (biz_user.exi_id if biz_user else None) or biz_exi_id or str(biz_user.id if biz_user else biz_id)
            share_url = request.build_absolute_uri(f"/biz/{share_ident}")
            profile_url = f"/api/business/{share_ident}/public/"
            enquiry_url = f"/api/business/{share_ident}/enquire/"
            note_text = (raw_b.get("personal_message") or raw_b.get("note") or "").strip()

            b_card = {
                "attachment_type": "business",
                "business_id": biz_user.id if biz_user else biz_id,
                "business_exi_id": biz_user.exi_id if biz_user else biz_exi_id,
                "business_name": biz_name,
                "display_name": (biz_user.display_name if biz_user else None) or biz_name,
                "category": categories[0] if categories else "General",
                "categories": categories,
                "address": biz_addr,
                "website": biz_web,
                "bio": biz_user.bio if biz_user else "",
                "rating": biz_prefs.get("rating", 4.9),
                "review_count": biz_prefs.get("review_count", 0),
                "recommendation_count": biz_prefs.get("recommendation_count", 1),
                "is_verified": shows_seal(biz_user, biz_prefs),
                "avatar_url": avatar_url,
                "note": note_text,
                "personal_message": note_text,
                "share_url": share_url,
                "profile_url": profile_url,
                "enquiry_url": enquiry_url,
                "recommended_by_id": request.user.id,
                "recommended_by_name": getattr(request.user, "display_name", None) or request.user.username,
                "recommended_at": timezone.now().isoformat(),
                "can_chat": True,
                "can_enquire": True,
                "can_view_catalog": len(biz_prefs.get("products", [])) > 0,
                "products_preview": biz_prefs.get("products", [])[:3],
            }

            msg = Message.objects.create(
                conversation_id=chat_id,
                sender=request.user,
                content=json.dumps(b_card),
                message_type="business",
                status="sent",
            )

        else:
            return Response(
                {"detail": f"Unknown attachment type '{att_type}'. Supported: camera, photos, documents, contacts, location, time_capsule, exi_pop, poll, business."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Save and validate -> update conversation & unread count
        Conversation.objects.filter(id=chat_id).update(updated_at=timezone.now())
        ConversationParticipant.objects.filter(conversation_id=chat_id).exclude(
            user=request.user
        ).update(unread_count=F("unread_count") + 1, deleted_at=None)

        # Deliver via WebSocket
        broadcast_chat_message(chat_id, msg)

        return Response(
            MessageSerializer(msg, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class ChatContactAttachmentView(APIView):
    """
    POST /api/chats/<chat_id>/attachments/contact/
    Dedicated endpoint for sharing contact data.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        data = dict(request.data)
        data["attachment_type"] = "contact"
        request._full_data = data
        return ChatAttachmentSendView().post(request, chat_id)


class ChatLocationAttachmentView(APIView):
    """
    POST /api/chats/<chat_id>/attachments/location/
    Dedicated endpoint for sharing GPS coordinates & live location.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        data = dict(request.data)
        data["attachment_type"] = "location"
        request._full_data = data
        return ChatAttachmentSendView().post(request, chat_id)


def _own_live_location(request, message_id):
    """The live location this person is sharing with that id, or None."""
    from .live_location import read_live

    msg = Message.objects.select_related("conversation").filter(
        id=message_id, sender=request.user, message_type="location"
    ).first()
    return msg if msg and read_live(msg) is not None else None


class LiveLocationUpdateView(APIView):
    """
    POST /api/messages/<id>/live-location/ {latitude, longitude, accuracy?, heading?, speed?}
    Where the person sharing is now. 410 `live_location_ended` tells the app
    to stop sending; so does 403 (blocked, left the chat).
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, message_id):
        from accounts.utils import throttle_request

        from .live_location import LiveLocationEnded, change_live
        from .serializers import LivePositionSerializer
        from .utils import check_send_permission

        msg = _own_live_location(request, message_id)
        if msg is None:
            return Response(
                {"detail": "Live location not found."}, status=status.HTTP_404_NOT_FOUND
            )
        if not ConversationParticipant.objects.filter(
            user=request.user, conversation_id=msg.conversation_id, deleted_at__isnull=True
        ).exists():
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)
        allowed, detail = check_send_permission(request.user, msg.conversation)
        if not allowed:
            return Response({"detail": detail}, status=status.HTTP_403_FORBIDDEN)
        allowed, retry_after = throttle_request(request, f"live_location:{message_id}", 60, 60)
        if not allowed:
            return Response(
                {"detail": "Too many updates. Send one every few seconds.", "retry_after": retry_after},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        ser = LivePositionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            return Response(change_live(msg.id, position=ser.validated_data))
        except LiveLocationEnded:
            return Response(
                {"detail": "This live location has ended.", "code": "live_location_ended"},
                status=status.HTTP_410_GONE,
            )


class LiveLocationStopView(APIView):
    """POST /api/messages/<id>/live-location/stop/ : stop sharing now. Always
    allowed to the person sharing, even after a block or leaving the chat."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, message_id):
        from .live_location import change_live

        msg = _own_live_location(request, message_id)
        if msg is None:
            return Response(
                {"detail": "Live location not found."}, status=status.HTTP_404_NOT_FOUND
            )
        return Response(change_live(msg.id))


class ChatLiveLocationsView(APIView):
    """GET /api/chats/<chat_id>/live-locations/ : who is sharing right now."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        from .live_location import active_in_chat

        participant = ConversationParticipant.objects.select_related("conversation").filter(
            user=request.user, conversation_id=chat_id, deleted_at__isnull=True
        ).first()
        if participant is None:
            return Response(
                {"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND
            )
        return Response({"results": active_in_chat(participant)})


class ChatTimeCapsulePreviewView(APIView):
    """
    POST /api/chats/<chat_id>/attachments/time-capsule/preview/
    POST /api/chats/<chat_id>/attachments/secret-letter/preview/
    POST /api/chats/<chat_id>/time-capsule/preview/

    Step 4 (Path A) & Step 5 (Path B): Preview the capsule or secret letter.
    Validates input without saving to database, returns simulated sender preview,
    recipient preview (sealed/redacted), countdown, theme styling, and seal endpoint.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        from .chat_permissions import check_chat_message_permission

        try:
            participant = ConversationParticipant.objects.select_related("conversation").get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        msg_allowed, msg_err = check_chat_message_permission(chat_id, request.user.id)
        if not msg_allowed:
            return Response({"detail": msg_err}, status=status.HTTP_403_FORBIDDEN)

        data = dict(request.data)
        path = request.path.lower()
        if "secret-letter" in path or data.get("capsule_type") in ("secret_letter", "letter"):
            data.setdefault("capsule_type", "secret_letter")

        ser = TimeCapsuleAttachmentSerializer(data=data)
        ser.is_valid(raise_exception=True)
        vdata = ser.validated_data

        now = timezone.now()
        unlock_at = vdata["unlock_at"]
        countdown_seconds = max(0, int((unlock_at - now).total_seconds()))
        capsule_type = vdata.get("capsule_type", "time_capsule")

        passcode = (vdata.get("passcode") or "").strip()
        has_passcode = bool(passcode)
        letter_theme = vdata.get("letter_theme", "classic")
        theme_details = LETTER_THEME_CONFIG.get(letter_theme, LETTER_THEME_CONFIG["classic"])
        reveal_style = vdata.get("reveal_style", "animated")
        secret_note = vdata.get("content") or vdata.get("note") or ""
        memories = vdata.get("memories", [])
        occasion = vdata.get("occasion", "secret")

        action_title = "Seal & Deliver" if capsule_type == "time_capsule" else "Seal & Send Letter"
        path_name = "Path B: Secret Letter" if capsule_type == "secret_letter" else "Path A: Time Capsule"
        seal_slug = "secret-letter" if capsule_type == "secret_letter" else "time-capsule"

        sender_preview = {
            "title": vdata.get("title") or ("Secret Letter" if capsule_type == "secret_letter" else "Time Capsule"),
            "capsule_type": capsule_type,
            "occasion": occasion,
            "unlock_at": unlock_at.isoformat(),
            "countdown_seconds": countdown_seconds,
            "note": secret_note,
            "memories": memories,
            "reveal_style": reveal_style,
            "letter_theme": letter_theme,
            "has_passcode": has_passcode,
            "passcode_hint": vdata.get("passcode_hint", ""),
            "theme_details": theme_details if capsule_type == "secret_letter" else None,
            "is_sealed": False,
            "status": "preview",
        }

        recipient_preview = {
            "title": sender_preview["title"],
            "capsule_type": capsule_type,
            "occasion": occasion,
            "unlock_at": unlock_at.isoformat(),
            "countdown_seconds": countdown_seconds,
            "note": None,
            "memories": [],
            "memories_count": len(memories),
            "reveal_style": reveal_style,
            "letter_theme": letter_theme,
            "has_passcode": has_passcode,
            "passcode_hint": vdata.get("passcode_hint", "") if has_passcode else "",
            "theme_details": theme_details if capsule_type == "secret_letter" else None,
            "is_sealed": True,
            "status": "sealed_preview",
            "message": f"Sealed! Unlocks in {countdown_seconds} seconds." if countdown_seconds > 0 else "Ready to unlock!",
        }

        return Response({
            "chat_id": str(chat_id),
            "capsule_type": capsule_type,
            "path": path_name,
            "action_button": action_title,
            "seal_endpoint": f"/api/chats/{chat_id}/attachments/{seal_slug}/",
            "seal_action_endpoint": f"/api/chats/{chat_id}/attachments/{seal_slug}/seal/",
            "sender_preview": sender_preview,
            "recipient_preview": recipient_preview,
            "theme_details": theme_details if capsule_type == "secret_letter" else None,
            "unlock_summary": {
                "preset": vdata.get("unlock_preset", "custom"),
                "unlock_at": unlock_at.isoformat(),
                "countdown_seconds": countdown_seconds,
            },
        }, status=status.HTTP_200_OK)


class ChatTimeCapsuleAttachmentView(APIView):
    """
    POST /api/chats/<chat_id>/attachments/time-capsule/
    POST /api/chats/<chat_id>/attachments/time-capsule/seal/
    POST /api/chats/<chat_id>/attachments/secret-letter/
    POST /api/chats/<chat_id>/attachments/secret-letter/seal/
    POST /api/chats/<chat_id>/time-capsule/
    POST /api/chats/<chat_id>/time-capsule/seal/
    Dedicated endpoint for sealing & delivering a Time Capsule (Path A Step 5)
    or sealing & sending a Secret Letter (Path B Step 6).
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        data = dict(request.data)
        ctype = data.get("capsule_type") or data.get("type") or ""
        if ctype in ("secret_letter", "letter") or "secret-letter" in request.path:
            data["attachment_type"] = "secret_letter"
        else:
            data["attachment_type"] = "time_capsule"
        request._full_data = data
        return ChatAttachmentSendView().post(request, chat_id)


class ChatTimeCapsuleDetailView(APIView):
    """
    GET /api/chats/<chat_id>/attachments/time-capsule/<message_id>/
    GET /api/chats/<chat_id>/time-capsule/<message_id>/
    Inspect a Time Capsule or Secret Letter: reveals secret content once unlock_at is reached
    and passcode (when required) is verified.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id, message_id):
        import json
        from .capsule_memories import (
            capsule_is_due, capsule_opened_state, memory_kinds, reveal_memories,
        )
        try:
            ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        try:
            msg = Message.objects.get(id=message_id, conversation_id=chat_id, message_type="capsule")
        except Message.DoesNotExist:
            return Response({"detail": "Time Capsule message not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            data = json.loads(msg.content)
        except Exception:
            data = {}

        now = timezone.now()
        is_sender = request.user.id == msg.sender_id
        is_unlocked = capsule_is_due(data, msg.scheduled_for, now)

        time_left_seconds = 0
        if msg.scheduled_for and msg.scheduled_for > now:
            time_left_seconds = int((msg.scheduled_for - now).total_seconds())

        has_passcode = bool(data.get("passcode") or data.get("has_passcode"))
        is_opened, opened_at = capsule_opened_state(data, msg.sender_id, request.user.id)
        is_passcode_required = has_passcode and not is_opened and not is_sender

        response_data = {
            "message_id": str(msg.id),
            "sender_id": msg.sender_id,
            "capsule_type": data.get("capsule_type", "time_capsule"),
            "title": data.get("title", "Time Capsule"),
            "occasion": data.get("occasion", "secret"),
            "reveal_style": data.get("reveal_style", "animated"),
            "letter_theme": data.get("letter_theme", "classic"),
            "lock_hint": data.get("lock_hint", ""),
            "passcode_hint": data.get("passcode_hint", ""),
            "theme": data.get("theme", "golden"),
            "unlock_at": msg.scheduled_for.isoformat() if msg.scheduled_for else None,
            "is_unlocked": is_unlocked,
            "countdown_seconds": time_left_seconds,
            "has_passcode": has_passcode,
            "is_passcode_required": is_passcode_required,
            "is_opened": is_opened,
            "memories_count": len(data.get("memories") or []),
            "memory_kinds": memory_kinds(data.get("memories")),
            "sealed_at": data.get("sealed_at"),
            "opened_at": opened_at,
            "open_endpoint": f"/api/chats/{chat_id}/attachments/time-capsule/{msg.id}/open/",
        }

        if (is_unlocked and not is_passcode_required) or is_sender:
            secret_note = data.get("secret_content") or data.get("content") or data.get("note") or msg.content
            response_data["secret_content"] = secret_note
            response_data["note"] = secret_note
            response_data["memories"] = reveal_memories(msg, data.get("memories"), request)
        else:
            response_data["secret_content"] = None
            response_data["note"] = None
            response_data["memories"] = []
            if not is_unlocked:
                response_data["message"] = f"Sealed! Unlocks in {time_left_seconds} seconds."
            else:
                response_data["message"] = "Unlocked! Passcode required to reveal note and memories."

        return Response(response_data)


class ChatTimeCapsuleOpenView(APIView):
    """
    POST /api/chats/<chat_id>/attachments/time-capsule/<message_id>/open/
    POST /api/chats/<chat_id>/time-capsule/<message_id>/open/
    Step 10: Opens a Time Capsule or Secret Letter.
    Validates unlock date, validates passcode when required, marks as opened, broadcasts WebSocket event,
    and returns revealed note and memories.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id, message_id):
        import json
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        from .capsule_memories import (
            capsule_opened_state, capsule_openings, memory_kinds, reveal_memories,
        )

        try:
            ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        try:
            msg = Message.objects.get(id=message_id, conversation_id=chat_id, message_type="capsule")
        except Message.DoesNotExist:
            return Response({"detail": "Time Capsule message not found."}, status=status.HTTP_404_NOT_FOUND)

        now = timezone.now()
        is_sender = request.user.id == msg.sender_id
        is_unlocked = bool((msg.is_scheduled is False and msg.status == 'sent') or (msg.scheduled_for and now >= msg.scheduled_for))

        if not is_unlocked and not is_sender:
            countdown = int((msg.scheduled_for - now).total_seconds()) if msg.scheduled_for else 0
            return Response({
                "detail": f"Time Capsule is still sealed. Unlocks in {countdown} seconds.",
                "countdown_seconds": countdown,
                "unlock_at": msg.scheduled_for.isoformat() if msg.scheduled_for else None,
            }, status=status.HTTP_403_FORBIDDEN)

        try:
            data = json.loads(msg.content)
        except Exception:
            data = {}

        # Passcode verification
        expected_passcode = (data.get("passcode") or "").strip()
        if expected_passcode and not is_sender:
            provided_passcode = (request.data.get("passcode") or "").strip()
            if provided_passcode != expected_passcode:
                return Response({
                    "detail": "Incorrect passcode.",
                    "passcode_hint": data.get("passcode_hint", ""),
                }, status=status.HTTP_401_UNAUTHORIZED)

        # A reader's first opening is recorded, once. The sender looking at
        # their own capsule is not an opening: it must neither unseal it nor
        # waive the passcode for the person it is for.
        newly_opened = False
        if not is_sender:
            with transaction.atomic():
                locked = Message.objects.select_for_update().get(pk=msg.pk)
                try:
                    data = json.loads(locked.content)
                except Exception:
                    data = {}
                openings = capsule_openings(data, msg.sender_id)
                newly_opened = str(request.user.id) not in openings
                if newly_opened:
                    openings[str(request.user.id)] = now.isoformat()
                    data["openings"] = openings
                    data["is_opened"] = True
                    data["is_unlocked"] = True
                    data["opened_by"] = request.user.id
                    data["opened_at"] = now.isoformat()
                    locked.content = json.dumps(data)
                    locked.save(update_fields=["content"])
            msg = locked
        is_opened, opened_at = capsule_opened_state(data, msg.sender_id, request.user.id)

        # Broadcast WebSocket event
        if newly_opened:
            try:
                channel_layer = get_channel_layer()
                async_to_sync(channel_layer.group_send)(
                    f"chat_{chat_id}",
                    {
                        "type": "capsule_opened",
                        "message_id": str(msg.id),
                        "chat_id": str(chat_id),
                        "opened_by": request.user.id,
                        "opened_by_name": request.user.first_name or request.user.username,
                        "capsule_type": data.get("capsule_type", "time_capsule"),
                        "reveal_style": data.get("reveal_style", "animated"),
                    }
                )
            except Exception:
                pass

        secret_note = data.get("secret_content") or data.get("content") or data.get("note") or ""
        memories = reveal_memories(msg, data.get("memories"), request)

        return Response({
            "detail": "Capsule opened successfully.",
            "message_id": str(msg.id),
            "capsule_type": data.get("capsule_type", "time_capsule"),
            "title": data.get("title", ""),
            "occasion": data.get("occasion", "secret"),
            "note": secret_note,
            "secret_content": secret_note,
            # The whole capsule, so a client can draw the opened card from
            # this answer alone rather than merging it into a stale copy.
            "unlock_at": msg.scheduled_for.isoformat() if msg.scheduled_for else None,
            "sealed_at": data.get("sealed_at"),
            "has_passcode": bool(expected_passcode),
            "passcode_hint": data.get("passcode_hint", ""),
            "memories_count": len(memories),
            "memory_kinds": memory_kinds(memories),
            "memories": memories,
            "reveal_style": data.get("reveal_style", "animated"),
            "letter_theme": data.get("letter_theme", "classic"),
            "opened_at": opened_at,
            "is_opened": is_opened,
            "is_unlocked": is_unlocked,
        }, status=status.HTTP_200_OK)


class TimeCapsuleCheckScheduledView(APIView):
    """
    POST /api/chats/time-capsules/check-scheduled/
    Trigger/webhook endpoint to run the Celery background task on demand
    for checking and delivering due Time Capsules & Secret Letters.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from chats.tasks import check_and_deliver_time_capsules
        count = check_and_deliver_time_capsules()
        return Response({
            "detail": "Processed scheduled time capsules successfully.",
            "delivered_count": count or 0,
        }, status=status.HTTP_200_OK)

    def get(self, request):
        return self.post(request)


class ChatExiPopAttachmentView(APIView):
    """
    POST /api/chats/<chat_id>/attachments/exi-pop/
    Dedicated endpoint for sending an interactive EXI Pop surprise.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        data = dict(request.data)
        data["attachment_type"] = "exi_pop"
        request._full_data = data
        return ChatAttachmentSendView().post(request, chat_id)


class ChatBusinessAttachmentView(APIView):
    """
    POST /api/chats/<chat_id>/attachments/business/
    Dedicated endpoint for sharing a business recommendation card in chat.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        data = dict(request.data)
        data["attachment_type"] = "business"
        request._full_data = data
        return ChatAttachmentSendView().post(request, chat_id)


class ChatExiPopOpenView(APIView):
    """
    POST /api/chats/<chat_id>/attachments/exi-pop/<message_id>/open/
    Record that recipient opened the pop and broadcast trigger event to WebSocket.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id, message_id):
        import json
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        try:
            ConversationParticipant.objects.get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        try:
            msg = Message.objects.get(id=message_id, conversation_id=chat_id, message_type="exi_pop")
        except Message.DoesNotExist:
            return Response({"detail": "EXI Pop not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            data = json.loads(msg.content)
        except Exception:
            data = {}

        data["is_opened"] = True
        data["opened_by"] = request.user.id
        data["opened_at"] = timezone.now().isoformat()
        msg.content = json.dumps(data)
        msg.save(update_fields=["content"])

        # Broadcast real-time interactive trigger event to all participants
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                f"chat_{chat_id}",
                {
                    "type": "exi_pop_opened",
                    "message_id": str(msg.id),
                    "pop_type": data.get("pop_type", "confetti"),
                    "effect": data.get("effect", "burst"),
                    "sound": data.get("sound", "pop"),
                    "intensity": data.get("intensity", "classic"),
                    "seed": data.get("seed", 0),
                    "combo": data.get("combo", 1),
                    "opened_by": request.user.id,
                    "opened_by_name": getattr(request.user, "display_name", None) or request.user.username,
                }
            )

        return Response({
            "detail": "EXI Pop opened successfully.",
            "message_id": str(msg.id),
            "pop_type": data.get("pop_type", "confetti"),
            "effect": data.get("effect", "burst"),
            "sound": data.get("sound", "pop"),
            "text": data.get("text", ""),
            "intensity": data.get("intensity", "classic"),
            "seed": data.get("seed", 0),
            "combo": data.get("combo", 1),
            "is_opened": True,
        })


class GroupPollCreateView(APIView):
    """
    POST /api/chats/<chat_id>/polls/
    POST /api/groups/<group_id>/polls/
    Create a new group poll.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id=None, group_id=None):
        target_chat_id = chat_id or group_id
        data = dict(request.data)
        data["attachment_type"] = "poll"
        request._full_data = data
        return ChatAttachmentSendView().post(request, target_chat_id)


class GroupPollDetailView(APIView):
    """
    GET /api/chats/<chat_id>/polls/<message_id>/
    GET /api/groups/<group_id>/polls/<message_id>/
    Inspect poll options, percentages, live vote counts, and user's voted choices.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, message_id, chat_id=None, group_id=None):
        target_chat_id = chat_id or group_id
        try:
            if target_chat_id:
                ConversationParticipant.objects.get(
                    user=request.user, conversation_id=target_chat_id, deleted_at__isnull=True
                )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        query = {"id": message_id, "message_type": "poll"}
        if target_chat_id:
            query["conversation_id"] = target_chat_id

        try:
            msg = Message.objects.get(**query)
        except Message.DoesNotExist:
            return Response({"detail": "Poll not found."}, status=status.HTTP_404_NOT_FOUND)

        if not target_chat_id:
            if not ConversationParticipant.objects.filter(
                user=request.user, conversation_id=msg.conversation_id, deleted_at__isnull=True
            ).exists():
                return Response({"detail": "Not a participant in this conversation."}, status=status.HTTP_403_FORBIDDEN)

        ser = MessageSerializer(msg, context={"request": request})
        return Response({
            "message_id": str(msg.id),
            "chat_id": str(msg.conversation_id),
            "sender_id": msg.sender_id,
            "created_at": msg.created_at.isoformat(),
            "poll": ser.data.get("attachment_data") or {},
        })


class GroupPollVoteView(APIView):
    """
    POST /api/chats/<chat_id>/polls/<message_id>/vote/
    POST /api/chats/polls/<message_id>/vote/
    Cast, change, or retract votes on a group poll.
    Payload: {"option_ids": ["opt-1-xxxx", ...], "retract": false}
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, message_id, chat_id=None, group_id=None):
        import json
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        from django.utils.dateparse import parse_datetime

        target_chat_id = chat_id or group_id
        query = {"id": message_id, "message_type": "poll"}
        if target_chat_id:
            query["conversation_id"] = target_chat_id

        try:
            msg = Message.objects.get(**query)
        except Message.DoesNotExist:
            return Response({"detail": "Poll not found."}, status=status.HTTP_404_NOT_FOUND)

        effective_chat_id = msg.conversation_id
        if not ConversationParticipant.objects.filter(
            user=request.user, conversation_id=effective_chat_id, deleted_at__isnull=True
        ).exists():
            return Response({"detail": "Not a participant in this chat."}, status=status.HTTP_403_FORBIDDEN)

        try:
            pdata = json.loads(msg.content)
        except Exception:
            pdata = {}

        now = timezone.now()
        expires_at_str = pdata.get("expires_at")
        if expires_at_str:
            try:
                exp_dt = parse_datetime(expires_at_str)
                if exp_dt and now >= exp_dt:
                    pdata["is_closed"] = True
                    msg.content = json.dumps(pdata)
                    msg.save(update_fields=["content"])
                    return Response({"detail": "This poll has expired and is closed."}, status=status.HTTP_400_BAD_REQUEST)
            except Exception:
                pass

        if pdata.get("is_closed"):
            return Response({"detail": "This poll is closed."}, status=status.HTTP_400_BAD_REQUEST)

        vote_ser = PollVoteSerializer(data=request.data)
        vote_ser.is_valid(raise_exception=True)
        selected_ids = list(vote_ser.validated_data["option_ids"])

        allow_multi = pdata.get("allow_multiple_answers", False)
        options = pdata.get("options", [])
        valid_option_ids = {opt["id"] for opt in options}

        invalid = set(selected_ids) - valid_option_ids
        if invalid:
            return Response({"detail": f"Invalid option IDs: {list(invalid)}"}, status=status.HTTP_400_BAD_REQUEST)

        if not allow_multi and len(selected_ids) > 1:
            return Response({"detail": "Multiple answers are not allowed for this poll."}, status=status.HTTP_400_BAD_REQUEST)

        user_id = request.user.id
        is_retract = request.data.get("retract", False)

        for opt in options:
            opt_id = opt["id"]
            voters = opt.setdefault("voter_ids", [])
            already_voted = user_id in voters

            if opt_id in selected_ids:
                if is_retract and already_voted:
                    voters.remove(user_id)
                elif not already_voted:
                    voters.append(user_id)
            else:
                if not allow_multi and already_voted:
                    voters.remove(user_id)

        msg.content = json.dumps(pdata)
        msg.save(update_fields=["content"])

        msg_ser = MessageSerializer(msg, context={"request": request})
        poll_res = msg_ser.data.get("attachment_data") or {}

        # Broadcast real-time WebSocket event to chat group
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                f"chat_{effective_chat_id}",
                {
                    "type": "poll_updated",
                    "message_id": str(msg.id),
                    "chat_id": str(effective_chat_id),
                    "poll": poll_res,
                    "voted_by": user_id,
                    "voted_by_name": getattr(request.user, "display_name", None) or request.user.username,
                }
            )

        return Response({
            "detail": "Vote recorded successfully.",
            "poll": poll_res,
        }, status=status.HTTP_200_OK)


class GroupPollCloseView(APIView):
    """
    POST /api/chats/<chat_id>/polls/<message_id>/close/
    POST /api/chats/polls/<message_id>/close/
    Close an active poll. Can only be performed by the poll creator or group admin.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, message_id, chat_id=None, group_id=None):
        import json
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        target_chat_id = chat_id or group_id
        query = {"id": message_id, "message_type": "poll"}
        if target_chat_id:
            query["conversation_id"] = target_chat_id

        try:
            msg = Message.objects.get(**query)
        except Message.DoesNotExist:
            return Response({"detail": "Poll not found."}, status=status.HTTP_404_NOT_FOUND)

        effective_chat_id = msg.conversation_id
        try:
            participant = ConversationParticipant.objects.get(
                user=request.user, conversation_id=effective_chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Not a participant in this conversation."}, status=status.HTTP_403_FORBIDDEN)

        is_creator = msg.sender_id == request.user.id
        is_admin = getattr(participant, "role", "") in ("admin", "owner")
        if not is_creator and not is_admin:
            return Response({"detail": "Only the poll creator or group admins can close this poll."}, status=status.HTTP_403_FORBIDDEN)

        try:
            pdata = json.loads(msg.content)
        except Exception:
            pdata = {}

        if pdata.get("is_closed"):
            msg_ser = MessageSerializer(msg, context={"request": request})
            return Response({
                "detail": "Poll is already closed.",
                "poll": msg_ser.data.get("attachment_data") or {},
            }, status=status.HTTP_200_OK)

        pdata["is_closed"] = True
        pdata["closed_at"] = timezone.now().isoformat()
        pdata["closed_by"] = request.user.id

        msg.content = json.dumps(pdata)
        msg.save(update_fields=["content"])

        msg_ser = MessageSerializer(msg, context={"request": request})
        poll_res = msg_ser.data.get("attachment_data") or {}

        # Broadcast closed event
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                f"chat_{effective_chat_id}",
                {
                    "type": "poll_closed",
                    "message_id": str(msg.id),
                    "chat_id": str(effective_chat_id),
                    "closed_by": request.user.id,
                    "poll": poll_res,
                }
            )

        return Response({
            "detail": "Poll closed successfully.",
            "poll": poll_res,
        }, status=status.HTTP_200_OK)


class ContactCardDetailView(APIView):
    """
    GET /api/chats/messages/<message_id>/contact-card/
    GET /api/chats/<chat_id>/messages/<message_id>/contact-card/
    Returns the rich Contact Sheet details shown in Image 2:
    - Contact Avatar + Verified checkmark badge
    - Full Name: "Rahul Kumar"
    - Role: "Software Engineer"
    - "On EXI" badge
    - Phone details: Country • Type ("India • Landline"), Number, Copyable
    - Role details: "Software Engineer"
    - Actions: Message button, Call button, Add contact button
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, message_id, chat_id=None):
        import json
        try:
            msg = Message.objects.get(id=message_id, message_type="contact")
        except Message.DoesNotExist:
            return Response({"detail": "Contact message not found."}, status=status.HTTP_404_NOT_FOUND)

        if not ConversationParticipant.objects.filter(
            user=request.user, conversation_id=msg.conversation_id, deleted_at__isnull=True
        ).exists():
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        try:
            cdata = json.loads(msg.content)
        except Exception:
            cdata = {}

        phone = cdata.get("phone", "")
        exi_id = cdata.get("exi_id", "")
        matched_user = None
        if phone:
            matched_user = User.objects.filter(phone=phone).first()
        if not matched_user and exi_id:
            matched_user = User.objects.filter(exi_id=exi_id).first()

        name = cdata.get("name", "Contact")
        role = cdata.get("role") or cdata.get("title") or "Software Engineer"
        phone_type = cdata.get("phone_type") or "Landline"
        country = cdata.get("country") or "India"
        is_on_exi = bool(matched_user) or cdata.get("is_on_exi", True)
        is_verified = cdata.get("is_verified", True)

        avatar_url = cdata.get("avatar_url")
        if not avatar_url and matched_user and getattr(matched_user, "profile_photo", None):
            try:
                avatar_url = request.build_absolute_uri(matched_user.profile_photo.url)
            except Exception:
                pass

        # Check if already in user's contacts
        from accounts.user_preferences import get_section_preferences
        contacts_pref = get_section_preferences(request.user.id, "contacts") or {}
        contact_list = contacts_pref.get("contact_list", [])
        is_saved = any(c.get("phone_number") == phone or c.get("phone") == phone for c in contact_list) if phone else False

        return Response({
            "message_id": str(msg.id),
            "contact": {
                "name": name,
                "role": role,
                "avatar_url": avatar_url,
                "is_verified": is_verified,
                "is_on_exi": is_on_exi,
                "badge": "On EXI" if is_on_exi else "Not on EXI",
                "phone_details": {
                    "label": f"{country} • {phone_type}",
                    "number": phone,
                    "country": country,
                    "type": phone_type,
                    "can_copy": True,
                },
                "role_details": {
                    "label": "Role",
                    "value": role,
                },
                "matched_user": {
                    "id": matched_user.id if matched_user else None,
                    "exi_id": matched_user.exi_id if matched_user else exi_id,
                    "username": matched_user.username if matched_user else None,
                } if matched_user else None,
                "actions": {
                    "can_message": True,
                    "can_call": True,
                    "is_saved_in_contacts": is_saved,
                    "start_chat_endpoint": "/api/chats/start/",
                    "start_chat_payload": {
                        "user_id": matched_user.id if matched_user else None,
                        "exi_id": matched_user.exi_id if matched_user else exi_id,
                        "phone_number": phone,
                    },
                    "call_endpoint": "/api/calls/initiate/",
                    "call_payload": {
                        "callee_id": matched_user.id if matched_user else None,
                        "call_type": "voice",
                    },
                    "save_contact_endpoint": f"/api/chats/messages/{msg.id}/save-contact/",
                }
            }
        })


class ContactCardSaveContactView(APIView):
    """
    POST /api/chats/messages/<message_id>/save-contact/
    POST /api/chats/<chat_id>/messages/<message_id>/save-contact/
    Implements the "[ + Add contact ]" button from the Contact Sheet in Image 2.
    Adds the shared contact directly into the user's address book.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, message_id, chat_id=None):
        import json
        import uuid
        try:
            msg = Message.objects.get(id=message_id, message_type="contact")
        except Message.DoesNotExist:
            return Response({"detail": "Contact message not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            cdata = json.loads(msg.content)
        except Exception:
            return Response({"detail": "Invalid contact data in message."}, status=status.HTTP_400_BAD_REQUEST)

        from accounts.user_preferences import get_section_preferences, update_section_preferences
        contacts_pref = get_section_preferences(request.user.id, "contacts") or {}
        contact_list = contacts_pref.get("contact_list", [])

        name = cdata.get("name", "").strip()
        parts = name.split(" ", 1)
        first_name = parts[0]
        last_name = parts[1] if len(parts) > 1 else ""
        phone = cdata.get("phone", "").strip()

        # Check if already saved
        existing = next((c for c in contact_list if c.get("phone_number") == phone or (c.get("first_name") == first_name and c.get("last_name") == last_name)), None)
        if existing:
            return Response({
                "detail": f"{name} is already in your contacts.",
                "contact": existing,
                "is_new": False,
            }, status=status.HTTP_200_OK)

        new_entry = {
            "id": f"cnt-{uuid.uuid4().hex[:8]}",
            "first_name": first_name,
            "last_name": last_name,
            "name": name,
            "phone_number": phone,
            "role": cdata.get("role", ""),
            "organization": cdata.get("organization", ""),
            "created_at": timezone.now().isoformat(),
        }
        contact_list.append(new_entry)
        update_section_preferences(request.user.id, "contacts", {"contact_list": contact_list})

        return Response({
            "detail": f"{name} added to your contacts.",
            "contact": new_entry,
            "is_new": True,
        }, status=status.HTTP_201_CREATED)


class MessageRetryView(APIView):
    """
    POST /api/messages/<message_id>/retry/
    POST /api/chats/<chat_id>/messages/<message_id>/retry/
    Handles the "! Not sent • Tap to retry" state shown in Image 1.
    Retries sending a previously failed message, validates permissions,
    transitions status to 'sent', and broadcasts over WebSocket.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, message_id, chat_id=None):
        try:
            msg = Message.objects.get(id=message_id)
        except Message.DoesNotExist:
            return Response({"detail": "Message not found."}, status=status.HTTP_404_NOT_FOUND)

        if msg.sender_id != request.user.id:
            return Response({"detail": "Can only retry your own messages."}, status=status.HTTP_403_FORBIDDEN)

        # Abuse & permission checks
        blocked_resp = guard_message_send(request, msg.conversation)
        if blocked_resp:
            return blocked_resp

        from .chat_permissions import check_chat_message_permission, check_chat_media_permission
        if msg.message_type in ("image", "video", "document"):
            allowed, err = check_chat_media_permission(msg.conversation_id, request.user.id)
            if not allowed:
                return Response({"detail": err}, status=status.HTTP_403_FORBIDDEN)
        else:
            allowed, err = check_chat_message_permission(msg.conversation_id, request.user.id)
            if not allowed:
                return Response({"detail": err}, status=status.HTTP_403_FORBIDDEN)

        # Transition status from failed to sent
        msg.status = "sent"
        msg.created_at = timezone.now()
        msg.save(update_fields=["status", "created_at"])

        Conversation.objects.filter(id=msg.conversation_id).update(updated_at=timezone.now())
        ConversationParticipant.objects.filter(conversation_id=msg.conversation_id).exclude(
            user=request.user
        ).update(unread_count=F("unread_count") + 1, deleted_at=None)

        broadcast_chat_message(msg.conversation_id, msg)

        return Response({
            "detail": "Message re-sent successfully.",
            "message": MessageSerializer(msg, context={"request": request}).data,
        }, status=status.HTTP_200_OK)


class MessageFailView(APIView):
    """
    POST /api/messages/<message_id>/fail/
    POST /api/chats/<chat_id>/messages/<message_id>/fail/
    Mark a message as failed to trigger the "! Not sent • Tap to retry" state.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, message_id, chat_id=None):
        try:
            msg = Message.objects.get(id=message_id, sender=request.user)
        except Message.DoesNotExist:
            return Response({"detail": "Message not found."}, status=status.HTTP_404_NOT_FOUND)

        msg.status = "failed"
        msg.save(update_fields=["status"])

        return Response({
            "detail": "Message marked as failed.",
            "message_id": str(msg.id),
            "status": "failed",
            "retry_hint": "Not sent • Tap to retry",
        }, status=status.HTTP_200_OK)


class DownloadAttachmentView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, message_id):
        try:
            msg = Message.objects.get(id=message_id)
        except Message.DoesNotExist:
            return Response(
                {"detail": "Message not found."}, status=status.HTTP_404_NOT_FOUND
            )

        if not ConversationParticipant.objects.filter(
            user=request.user,
            conversation_id=msg.conversation_id,
            deleted_at__isnull=True,
        ).exists():
            return Response(
                {"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN
            )
        if msg.attachment_purged_at is not None:
            return _media_gone_response(msg.attachment_purged_at)
        if MessageClearance.objects.filter(message=msg, user=request.user).exists():
            return _media_cleared_response()
        if not msg.attachment:
            return Response(
                {"detail": "This message has no attachment."},
                status=status.HTTP_404_NOT_FOUND,
            )

        inline = _inline_response(
            request, msg.attachment, msg.attachment_mime_type, msg.attachment_name
        )
        if inline is not None:
            return inline
        return FileResponse(
            msg.attachment.open("rb"),
            as_attachment=True,
            filename=msg.attachment_name,
            content_type=msg.attachment_mime_type or "application/octet-stream",
        )


def _inline_response(request, file, mime_type, file_name):
    """For `?inline=1`: the photo, video or audio to show in place, with byte
    ranges so a video can be played and seeked before it has all arrived.
    None when it wasn't asked for, or the file isn't safe to show in place.
    """
    import mimetypes
    from types import SimpleNamespace

    from .capsule_memories import _ranged_file_response
    from .shared_media import can_view_inline

    mime_type = mime_type or mimetypes.guess_type(file_name or '')[0]
    if request.query_params.get('inline') not in ('1', 'true') or not can_view_inline(mime_type):
        return None
    return _ranged_file_response(
        request, SimpleNamespace(file=file, mime_type=mime_type, file_name=file_name)
    )


def _media_gone_response(purged_at=None):
    """410 for an attachment the server no longer holds (media retention).

    `code` lets the app tell this apart from a failed download: it shows the
    file as no longer available rather than offering a retry.
    """
    return Response(
        {
            "detail": "This file is no longer on the server. Ask the sender to send it again.",
            "code": "media_expired",
            "purged_at": purged_at,
        },
        status=status.HTTP_410_GONE,
    )


def _media_cleared_response():
    """410 for a file this person removed for themselves (Clear media)."""
    return Response(
        {
            "detail": "You removed this file from your storage.",
            "code": "media_cleared",
        },
        status=status.HTTP_410_GONE,
    )


def _id_list(raw):
    """A list of ids from JSON (a list) or a form (comma separated)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [part for part in raw.split(",")]
    if not isinstance(raw, (list, tuple)):
        return None
    ids = []
    for item in raw:
        try:
            ids.append(str(uuid.UUID(str(item).strip())))
        except (ValueError, AttributeError, TypeError):
            continue
    return ids


class AttachmentAckView(APIView):
    """
    POST /api/media/acks/
    {"message_ids": [...], "media_ids": [...]}

    The app calls this after it has written received attachments to durable
    storage on the phone. When every recipient has confirmed, the server copy
    is scheduled for deletion (see chats/media_retention.py). Batched and
    idempotent: ids that can't be acknowledged come back in `ignored`.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .media_retention import MAX_ACK_IDS, record_downloads

        message_ids = _id_list(request.data.get("message_ids"))
        media_ids = _id_list(request.data.get("media_ids"))
        if message_ids is None or media_ids is None:
            return Response(
                {"detail": "message_ids and media_ids must be lists of ids."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not message_ids and not media_ids:
            return Response(
                {"detail": "Provide message_ids and/or media_ids."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(message_ids) + len(media_ids) > MAX_ACK_IDS:
            return Response(
                {"detail": f"At most {MAX_ACK_IDS} ids per request."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        result = record_downloads(request.user, message_ids, media_ids)
        return Response(result.as_dict(), status=status.HTTP_200_OK)


class MessageAttachmentAckView(APIView):
    """POST /api/messages/<id>/attachment/ack/ — one message's ack."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, message_id):
        from .media_retention import record_downloads

        result = record_downloads(request.user, [message_id], [])
        if str(message_id) not in result.acked:
            return Response(
                {"detail": "Nothing to acknowledge for this message.", **result.as_dict()},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(result.as_dict(), status=status.HTTP_200_OK)


class AttachmentReuploadView(APIView):
    """
    POST /api/messages/<id>/attachment/reupload/  (multipart: file)

    The sender puts back a file the server already deleted, from the copy on
    their phone, so recipients who missed it can fetch it. Only for the
    sender, only once the file is gone, and only a file of the same kind.
    Recipients who already confirmed the download keep their receipts.
    """

    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, message_id):
        from .media_retention import MEDIA_MESSAGE_TYPES, initial_expiry, pending_recipient_ids, delivered_grace

        try:
            msg = Message.objects.select_related("media").get(id=message_id)
        except Message.DoesNotExist:
            return Response({"detail": "Message not found."}, status=status.HTTP_404_NOT_FOUND)
        if msg.sender_id != request.user.id:
            return Response(
                {"detail": "Only the sender can upload this file again."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if msg.message_type not in MEDIA_MESSAGE_TYPES:
            return Response(
                {"detail": "This message has no file."}, status=status.HTTP_400_BAD_REQUEST
            )
        if msg.attachment_purged_at is None:
            return Response(
                {"detail": "The server still has this file.", "code": "media_available"},
                status=status.HTTP_409_CONFLICT,
            )
        if not ConversationParticipant.objects.filter(
            user=request.user, conversation_id=msg.conversation_id, deleted_at__isnull=True
        ).exists():
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        upload = MediaMessageUploadSerializer(
            data={"file": request.FILES.get("file"), "media_type": msg.message_type}
        )
        upload.is_valid(raise_exception=True)
        uploaded_file = upload.validated_data["file"]

        if not pending_recipient_ids(msg):
            # Everyone already has it: storing it again would only cost money.
            return Response(
                {"detail": "Everyone in this chat already has this file.", "code": "media_delivered"},
                status=status.HTTP_409_CONFLICT,
            )

        msg.attachment = uploaded_file
        msg.attachment_size = uploaded_file.size
        msg.attachment_mime_type = uploaded_file.content_type or msg.attachment_mime_type
        if not msg.attachment_name:
            msg.attachment_name = uploaded_file.name
        msg.attachment_purged_at = None
        msg.attachment_purge_after = None
        msg.attachment_expires_at = initial_expiry()
        # The new file lives on the message; the old upload record is spent.
        msg.media = None
        msg.save(update_fields=[
            "attachment", "attachment_size", "attachment_mime_type", "attachment_name",
            "attachment_purged_at", "attachment_purge_after", "attachment_expires_at", "media",
        ])

        data = MessageSerializer(msg, context={"request": request}).data
        broadcast_attachment_update(msg.conversation_id, msg.id, available=True)
        return Response(data, status=status.HTTP_200_OK)


class MessageStatusUpdateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, message_id):
        new_status = request.data.get("status")
        if new_status not in ["delivered", "read"]:
            return Response(
                {"detail": "Invalid status."}, status=status.HTTP_400_BAD_REQUEST
            )

        try:
            msg = Message.objects.get(id=message_id)
            if msg.sender == request.user:
                return Response(
                    {"detail": "Cannot update own message status."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not ConversationParticipant.objects.filter(
                user=request.user, conversation_id=msg.conversation_id
            ).exists():
                return Response(
                    {"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN
                )

            from .utils import advance_message_status, read_receipts_enabled

            # A user who turned read receipts off still clears their own unread
            # badge, but the sender is not told the message was read.
            share_receipt = new_status == "delivered" or read_receipts_enabled(request.user)

            advanced = share_receipt and advance_message_status(msg, new_status)

            if new_status == "read":
                ConversationParticipant.objects.filter(
                    user=request.user, conversation_id=msg.conversation_id
                ).update(unread_count=0)

            if advanced:
                broadcast_message_status(
                    msg.conversation_id, msg.id, new_status, sender_id=msg.sender_id
                )
            return Response(MessageSerializer(msg).data)
        except Message.DoesNotExist:
            return Response(
                {"detail": "Message not found."}, status=status.HTTP_404_NOT_FOUND
            )

class MessageEditDeleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, message_id):
        try:
            msg = Message.objects.get(id=message_id)
        except Message.DoesNotExist:
            return Response({"detail": "Message not found."}, status=status.HTTP_404_NOT_FOUND)

        if msg.sender != request.user:
            return Response({"detail": "You can only edit your own messages."}, status=status.HTTP_403_FORBIDDEN)

        from django.utils import timezone
        from datetime import timedelta
        if timezone.now() - msg.created_at > timedelta(minutes=15):
            return Response({"detail": "Time window to edit this message has passed."}, status=status.HTTP_400_BAD_REQUEST)
            
        content = request.data.get("content")
        if content is None:
            return Response({"detail": "Content is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        from .utils import GROUP_DISABLED, group_is_disabled
        if group_is_disabled(msg.conversation_id):
            return Response({"detail": GROUP_DISABLED}, status=status.HTTP_403_FORBIDDEN)

        msg.content = content
        msg.save(update_fields=["content"])
        
        # In a real app we'd broadcast the edit here
        return Response(MessageSerializer(msg).data)

    def delete(self, request, message_id):
        try:
            msg = Message.objects.get(id=message_id)
        except Message.DoesNotExist:
            return Response({"detail": "Message not found."}, status=status.HTTP_404_NOT_FOUND)

        delete_for_everyone = str(request.data.get("delete_for_everyone", "false")).lower() == "true"

        if delete_for_everyone:
            if msg.sender != request.user:
                return Response({"detail": "You can only delete your own messages for everyone."}, status=status.HTTP_403_FORBIDDEN)
            
            # Its stored file goes with it; deleting only the row used to
            # leave the file in storage, paid for and unreachable.
            from .media_retention import purge_message_attachment
            if msg.has_stored_attachment:
                purge_message_attachment(msg)
            msg.delete()
            return Response({"detail": "Message deleted for everyone."}, status=status.HTTP_200_OK)
        else:
            # Delete for me: hidden from this person's history only.
            if not ConversationParticipant.objects.filter(
                user=request.user, conversation_id=msg.conversation_id
            ).exists():
                return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)
            from .media_retention import clear_for_user
            clear_for_user(request.user, [msg], hide_messages=True)
            return Response({"detail": "Message deleted for you."}, status=status.HTTP_200_OK)


# --- Appended from call_views.py ---

from django.conf import settings
from .utils import (
    broadcast_call_event,
    broadcast_call_signal,
    broadcast_to_user,
    get_call_audio_config,
    get_ice_servers_for_user,
    has_call_socket,
    mark_call_ringing,
    notify_call_status_push,
    notify_incoming_call,
    notify_missed_call,
)
from .call_lifecycle import (
    RING_TIMEOUT,
    close_call,
    expire_stale_calls,
    supersede_own_calls,
    touch_heartbeat,
)
from . import group_calls
from .group_calls import GroupCallError


def _call_response(call, request, http_status=status.HTTP_200_OK):
    return Response(CallSerializer(call, context={'request': request}).data, status=http_status)


def _get_participant_call(user, call_id, *, allow_group_members=False):
    """The call, if [user] is in it. Group calls: anyone who was rung or
    joined; with [allow_group_members], any current member of the group
    (joining from the chat's "ongoing call" banner)."""
    try:
        call = Call.objects.select_related(
            'conversation', 'caller', 'callee'
        ).prefetch_related('participants__user').get(id=call_id)
    except Call.DoesNotExist:
        return None, Response({'detail': 'Call not found.'}, status=status.HTTP_404_NOT_FOUND)

    if call.is_group:
        allowed = any(p.user_id == user.id for p in call.participants.all()) or (
            allow_group_members and group_calls.is_group_member(call.conversation_id, user.id)
        )
    else:
        allowed = user.id in (call.caller_id, call.callee_id)
    if not allowed:
        return None, Response({'detail': 'Not a participant.'}, status=status.HTTP_403_FORBIDDEN)

    return call, None


def _group_error(request, exc):
    body = {'detail': exc.detail, 'code': exc.code}
    if exc.call is not None:
        body['call'] = CallSerializer(exc.call, context={'request': request}).data
    return Response(body, status=exc.status)


def _group_call_response(call, request, http_status=status.HTTP_200_OK):
    """The call, plus this person's LiveKit room token."""
    call = Call.objects.select_related('conversation', 'caller', 'callee').prefetch_related(
        'participants__user'
    ).get(id=call.id)
    data = CallSerializer(call, context={'request': request}).data
    try:
        data = {**data, 'livekit': group_calls.token_for(call, request.user)}
    except GroupCallError:
        data = {**data, 'livekit': None}
    return Response(data, status=http_status)


class InitiateCallView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from adminpanel.services import refuse_if_off

        is_video = request.data.get('call_type') == 'video'
        refused = refuse_if_off('video_calls_enabled' if is_video else 'voice_calls_enabled')
        if refused is not None:
            return refused
        try:
            is_group = Conversation.objects.filter(
                id=request.data.get('chat_id'), type='group'
            ).exists()
        except Exception:  # not a UUID: let the serializer say so
            is_group = False
        if is_group:
            serializer = InitiateCallSerializer(data=request.data, context={'request': request})
            serializer.is_valid(raise_exception=True)
            return self._start_group_call(request, serializer.validated_data)
        return self._start_direct_call(request)

    def _start_group_call(self, request, data):
        """Starts the group's call, or joins the one already going (200)."""
        try:
            call, created = group_calls.start_group_call(
                request.user, data['conversation'], data['call_type']
            )
        except GroupCallError as exc:
            return _group_error(request, exc)
        return _group_call_response(
            call, request, status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )

    def _start_direct_call(self, request):
        User = get_user_model()
        with transaction.atomic():
            # One call placement per user at a time: a double tap, or two
            # devices dialing at once, can't create two ringing calls.
            User.objects.select_for_update().filter(id=request.user.id).first()

            serializer = InitiateCallSerializer(data=request.data, context={'request': request})
            serializer.is_valid(raise_exception=True)

            # Calls this person walked away from (app killed, network gone,
            # a hang-up that never reached us) are closed here instead of
            # blocking them. Only a call with a live heartbeat survives.
            busy = supersede_own_calls(request.user)
            if busy is not None:
                return Response(
                    {
                        'detail': 'You are already in a call on another device.',
                        'code': 'already_in_call',
                        'call': CallSerializer(busy, context={'request': request}).data,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            call = Call.objects.create(
                conversation=serializer.validated_data['conversation'],
                caller=request.user,
                callee=serializer.validated_data['callee'],
                call_type=serializer.validated_data['call_type'],
                status='ringing',
                last_heartbeat_at=timezone.now(),
            )

        call_data = CallSerializer(call, context={'request': request}).data
        callee_online = has_call_socket(call.callee_id)
        broadcast_to_user(call.callee_id, 'incoming_call', call_data)
        try:
            pushed = notify_incoming_call(call) or 0
        except Exception:
            pushed = 0

        # online  -> the callee's app has a call socket open: it rings now
        # push    -> app is closed; a wake-up push was handed to FCM/APNs
        # offline -> nothing can reach them yet. The call keeps ringing: if
        #            they open the app before RING_TIMEOUT it is delivered on
        #            connect (UserCallConsumer); otherwise it becomes missed.
        if callee_online:
            reachability = 'online'
        elif pushed:
            reachability = 'push'
        else:
            reachability = 'offline'
        call_data = {**call_data, 'callee_reachability': reachability}
        broadcast_to_user(call.caller_id, 'outgoing_call', call_data)
        if callee_online:
            mark_call_ringing(call, request)

        return Response(call_data, status=status.HTTP_201_CREATED)


class CallRingingView(APIView):
    """`POST calls/<id>/ringing/` — callee's device is showing the call (e.g.
    CallKit / ConnectionService raised from the wake-up push before any
    socket is open). The caller gets `call_ringing` once."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        if call.is_group:
            group_calls.report_ringing(call, request.user)
            return _call_response(call, request)
        if call.callee_id != request.user.id:
            return Response(
                {'detail': 'Only the callee can report ringing.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        mark_call_ringing(call, request)
        return _call_response(call, request)


class CallPushActionView(APIView):
    """`POST calls/<id>/push-action/` `{"token", "action": "ringing"|"decline"}`

    Used by the phone's native push handler while the app is closed: it has
    the wake-up push but no signed-in Dart side, so no JWT. The push carried
    a signed token bound to this call and callee (utils.make_call_push_token).

    * ringing -> the caller's screen goes "Calling…" -> "Ringing…"
    * decline -> the call is rejected at once, instead of ringing out
    """

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    # Ring window plus slack for a slow tap on "Decline".
    TOKEN_MAX_AGE = int(RING_TIMEOUT.total_seconds()) + 60

    def post(self, request, call_id):
        from .utils import read_call_push_token

        user_id = read_call_push_token(
            request.data.get('token'), call_id, self.TOKEN_MAX_AGE
        )
        if user_id is None:
            return Response({'detail': 'Invalid or expired token.'}, status=status.HTTP_403_FORBIDDEN)
        user = get_user_model().objects.filter(id=user_id, is_active=True).first()
        if user is None:
            return Response({'detail': 'Invalid or expired token.'}, status=status.HTTP_403_FORBIDDEN)

        action = str(request.data.get('action') or '').strip().lower()
        # The rest of the call code reads request.user.
        request.user = user
        if action == 'ringing':
            return CallRingingView().post(request, call_id)
        if action == 'decline':
            return RejectCallView().post(request, call_id)
        return Response({'detail': 'Unknown action.'}, status=status.HTTP_400_BAD_REQUEST)


class ChatPushActionView(APIView):
    """`POST chats/<id>/push-action/`
    `{"token", "action": "reply", "content", "client_id"}` or
    `{"token", "action": "read"}`

    Inline Reply and Mark as read on a message notification, sent by the
    phone's native code while exi is closed: no JWT, but the push carried a
    token bound to this chat, this user and their session generation
    (utils.make_chat_push_token). A reply runs the normal send path, so
    flood limits, blocks, idempotency (client_id) and fan-out all apply.
    """

    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def post(self, request, chat_id):
        from .utils import read_chat_push_token

        user = read_chat_push_token(request.data.get('token'), chat_id)
        if user is None:
            return Response({'detail': 'Invalid or expired token.'}, status=status.HTTP_403_FORBIDDEN)
        # The rest of the chat code reads request.user.
        request.user = user

        action = str(request.data.get('action') or '').strip().lower()
        if action == 'reply':
            if not str(request.data.get('content') or '').strip():
                return Response({'content': 'Empty reply.'}, status=status.HTTP_400_BAD_REQUEST)
            response = SendMessageView().post(request, chat_id)
            if response.status_code in (200, 201):
                # Answering a chat reads it, as on WhatsApp.
                MarkChatReadView().patch(request, chat_id)
            return response
        if action == 'read':
            return MarkChatReadView().patch(request, chat_id)
        return Response({'detail': 'Unknown action.'}, status=status.HTTP_400_BAD_REQUEST)


class AcceptCallView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id, allow_group_members=True)
        if error:
            return error

        if call.is_group:
            return _join_group_call(request, call)

        if call.callee_id != request.user.id:
            return Response(
                {'detail': 'Only the callee can accept the call.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        with transaction.atomic():
            call = Call.objects.select_for_update(of=('self',)).select_related(
                'conversation', 'caller', 'callee'
            ).get(id=call.id)
            if call.status == 'ringing' and call.started_at < timezone.now() - RING_TIMEOUT:
                close_call(call, 'missed')
            if call.status != 'ringing':
                return Response(
                    {'detail': 'This call is no longer ringing.', 'status': call.status},
                    status=status.HTTP_409_CONFLICT,
                )

            now = timezone.now()
            call.status = 'active'
            call.answered_at = now
            call.last_heartbeat_at = now
            call.save(update_fields=['status', 'answered_at', 'last_heartbeat_at'])

        broadcast_call_event(call, 'call_accepted', request)
        notify_call_status_push(call, 'call_accepted')
        return Response(CallSerializer(call, context={'request': request}).data)


class RejectCallView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error

        if call.is_group:
            return _call_response(group_calls.decline_group_call(call, request.user), request)

        if call.callee_id != request.user.id:
            return Response(
                {'detail': 'Only the callee can reject the call.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        # Optional {"message": "..."}: decline with a quick reply ("I'm in a
        # meeting"). The decline itself is unchanged and never waits on it.
        from .call_quick_replies import read_decline_message, send_decline_message

        text, client_id = read_decline_message(request.data)
        if text is not None and call.status == 'active':
            # Answered meanwhile (another of their phones): a quick reply
            # declines a ringing call, it never hangs up a live one.
            return Response(
                {'detail': 'This call was already answered.', 'code': 'call_answered'},
                status=status.HTTP_409_CONFLICT,
            )
        response = _leave_call(request, call)
        if text is not None and response.status_code == status.HTTP_200_OK:
            response.data = {
                **response.data,
                'quick_reply': send_decline_message(request, call, text, client_id),
            }
        return response


class CancelCallView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error

        if call.is_group:
            return _call_response(group_calls.leave_group_call(call, request.user), request)

        if call.caller_id != request.user.id:
            return Response(
                {'detail': 'Only the caller can cancel the call.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        return _leave_call(request, call)


class EndCallView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error

        if call.is_group:
            # Hanging up in a group call: the call goes on for the others.
            return _call_response(group_calls.leave_group_call(call, request.user), request)
        return _leave_call(request, call)


def _join_group_call(request, call):
    try:
        call = group_calls.join_group_call(call, request.user)
    except GroupCallError as exc:
        return _group_error(request, exc)
    return _group_call_response(call, request)


class JoinCallView(APIView):
    """`POST calls/<id>/join/` — join a group call: answering the ring, or
    from the chat's "ongoing call" banner. Returns the call and `livekit`
    ({url, room, token, identity, expires_in}) to connect with."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id, allow_group_members=True)
        if error:
            return error
        if not call.is_group:
            return Response(
                {'detail': 'Use accept/ for a 1:1 call.', 'code': 'not_group_call'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return _join_group_call(request, call)


class CallTokenView(APIView):
    """`POST calls/<id>/token/` — a fresh LiveKit token for someone already
    in the group call (reconnecting after the old one expired)."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        if not call.is_group:
            return Response({'detail': 'Not a group call.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            return Response(group_calls.token_for(call, request.user))
        except GroupCallError as exc:
            return _group_error(request, exc)


class CallInviteView(APIView):
    """`POST calls/<id>/invite/` {"user_ids": [..]} — ring more group
    members into the call. Only someone in the call can invite."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        if not call.is_group:
            return Response({'detail': 'Not a group call.'}, status=status.HTTP_400_BAD_REQUEST)
        raw = request.data.get('user_ids')
        if not isinstance(raw, list) or not raw:
            return Response({'detail': 'user_ids must be a non-empty list.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            user_ids = [int(u) for u in raw][:100]
        except (TypeError, ValueError):
            return Response({'detail': 'user_ids must be user ids.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            rung = group_calls.invite_to_group_call(call, request.user, user_ids)
        except GroupCallError as exc:
            return _group_error(request, exc)
        call.refresh_from_db()
        data = CallSerializer(call, context={'request': request}).data
        return Response({**data, 'invited_user_ids': rung})


class CallUpgradeView(APIView):
    """`POST calls/<id>/upgrade/` {"user_ids": [..]} — add people to a live
    1:1 call: it becomes a group call (same id; media moves to LiveKit) and
    rings them. Either person in the call may do it. Answers with the call,
    `invited_user_ids`, and the caller's LiveKit room token. On a call that
    is already a group call, this is the same as `invite/`."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        raw = request.data.get('user_ids')
        if not isinstance(raw, list) or not raw:
            return Response({'detail': 'user_ids must be a non-empty list.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            user_ids = [int(u) for u in raw][:100]
        except (TypeError, ValueError):
            return Response({'detail': 'user_ids must be user ids.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            call, rung = group_calls.upgrade_direct_call(call, request.user, user_ids)
        except GroupCallError as exc:
            return _group_error(request, exc)
        response = _group_call_response(call, request)
        response.data = {**response.data, 'invited_user_ids': rung}
        return response


class ChatActiveCallView(APIView):
    """`GET chats/<chat_id>/active-call/` — the group's ongoing call, for the
    "Join" banner; `{"call": null}` when there is none."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        if not group_calls.is_group_member(chat_id, request.user.id):
            return Response({'detail': 'Conversation not found.'}, status=status.HTTP_404_NOT_FOUND)
        expire_stale_calls(user_ids=[request.user.id])
        call = group_calls.live_group_call(chat_id)
        if call is None:
            return Response({'call': None})
        return Response({'call': CallSerializer(call, context={'request': request}).data})


def _recording_error(exc):
    return Response({'detail': exc.detail, 'code': exc.code}, status=exc.status)


class CallRecordingStartView(APIView):
    """`POST calls/<id>/recording/start/` — record the call (anyone in it,
    once connected). Everyone in the call gets `call_recording_started`.
    Returns the call (with `recording`); for a 1:1 call also
    `recording_room` ({url, room, token, …}): the LiveKit room this phone
    sends its media into while the call is recorded."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        from . import call_recordings
        from .call_recordings import RecordingError

        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        try:
            _rec, started = call_recordings.start(call, request.user)
            room = None if call.is_group else call_recordings.token_for(call, request.user)
        except RecordingError as exc:
            return _recording_error(exc)
        call.refresh_from_db()
        data = CallSerializer(call, context={'request': request}).data
        return Response(
            {**data, 'recording_room': room},
            status=status.HTTP_201_CREATED if started else status.HTTP_200_OK,
        )


class CallRecordingStopView(APIView):
    """`POST calls/<id>/recording/stop/` — stop recording (anyone in the
    call). The file reaches the chat once LiveKit has uploaded it."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        from . import call_recordings
        from .call_recordings import RecordingError

        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        try:
            call_recordings.stop(call, request.user)
        except RecordingError as exc:
            return _recording_error(exc)
        call.refresh_from_db()
        return _call_response(call, request)


class CallRecordingTokenView(APIView):
    """`POST calls/<id>/recording/token/` — for a 1:1 call being recorded:
    LiveKit details to send this phone's media into the recording room
    (the other side calls it on `call_recording_started`)."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        from . import call_recordings
        from .call_recordings import RecordingError

        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        try:
            return Response(call_recordings.token_for(call, request.user))
        except RecordingError as exc:
            return _recording_error(exc)


class CallCaptionsView(APIView):
    """`POST calls/<id>/captions/` `{"enabled": true|false}` — live captions
    on or off, for the person asking. Everyone in the call gets
    `call_captions_changed` (the call, with `caption_viewers`): while anyone
    has them on, each phone turns its own speaker's voice into text."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        from . import call_captions
        from .call_captions import CaptionError

        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        enabled = request.data.get('enabled', True)
        if not isinstance(enabled, bool):
            return Response(
                {'detail': '`enabled` must be true or false.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            call_captions.set_captions(call, request.user, enabled)
        except CaptionError as exc:
            return _recording_error(exc)
        return _call_response(call, request)


class CallTranscriptStartView(APIView):
    """`POST calls/<id>/transcript/start/` — transcribe the call (anyone in
    it, once connected). Everyone gets `call_transcript_started`."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        from . import call_captions
        from .call_captions import CaptionError

        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        try:
            _t, started = call_captions.start_transcript(call, request.user)
        except CaptionError as exc:
            return _recording_error(exc)
        call.refresh_from_db()
        return _call_response(
            call, request, status.HTTP_201_CREATED if started else status.HTTP_200_OK,
        )


class CallTranscriptStopView(APIView):
    """`POST calls/<id>/transcript/stop/` — stop transcribing (anyone in the
    call). The transcript is posted into the chat as a .txt file."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        from . import call_captions
        from .call_captions import CaptionError

        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        try:
            call_captions.stop_transcript(call, request.user)
        except CaptionError as exc:
            return _recording_error(exc)
        call.refresh_from_db()
        return _call_response(call, request)


class CallHandView(APIView):
    """`POST calls/<id>/hand/` {"raised": true|false} — raise or lower your
    hand in a group call. Returns the call; everyone else gets
    `hand_raised` / `hand_lowered`."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        raised = request.data.get('raised')
        if not isinstance(raised, bool):
            return Response({'detail': 'raised must be true or false.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            call = group_calls.set_hand_raised(call, request.user, raised)
        except GroupCallError as exc:
            return _group_error(request, exc)
        return _call_response(
            Call.objects.select_related('conversation', 'caller', 'callee')
            .prefetch_related('participants__user').get(id=call.id),
            request,
        )


class LiveKitWebhookView(APIView):
    """`POST calls/livekit/webhook/` — LiveKit's participant / room events.
    Authenticated by LiveKit's signature over the body, not by a user."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []  # LiveKit's signature is the auth

    def post(self, request):
        from . import livekit

        body = request.body
        event = livekit.verify_webhook(body, request.headers.get('Authorization', ''))
        if event is None:
            return Response({'detail': 'Bad signature.'}, status=status.HTTP_401_UNAUTHORIZED)
        result = group_calls.handle_livekit_event(event)
        return Response({'result': result})


def _leave_call(request, call):
    """[request.user] is leaving [call], whichever button they pressed.

    cancel / reject / end all mean "I'm out", and must never leave a live
    row behind: a cancel that loses the race with an accept would otherwise
    keep the call `active` forever. So, under a row lock:

    * already over          -> 200 with the call as it is (idempotent)
    * ringing, caller left  -> cancelled (+ missed-call notice)
    * ringing, callee left  -> rejected
    * active                -> ended
    """
    with transaction.atomic():
        call = Call.objects.select_for_update(of=('self',)).select_related(
            'conversation', 'caller', 'callee'
        ).get(id=call.id)
        if call.is_terminal:
            return _call_response(call, request)

        if call.status == 'ringing':
            if call.caller_id == request.user.id:
                call.finalize('cancelled')
                event = 'call_cancelled'
            else:
                call.finalize('rejected')
                event = 'call_rejected'
        else:
            call.finalize('ended')
            event = 'call_ended'

    broadcast_call_event(call, event, request)
    notify_call_status_push(call, event)
    if event == 'call_cancelled':
        notify_missed_call(call)
    return _call_response(call, request)


class CallDetailView(APIView):
    """`GET calls/<id>/` — the call as it stands. Also the call's heartbeat:
    clients poll it every ~15s while the call is live, and a call nobody
    polls is closed by call_lifecycle."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        if call.status in ('ringing', 'active'):
            expire_stale_calls(user_ids=[request.user.id])
            touch_heartbeat(call.id, request.user.id)
            call.refresh_from_db()
        return _call_response(call, request)


class CallHeartbeatView(APIView):
    """`POST calls/<id>/heartbeat/` — "I'm still in this call". Returns the
    call; a terminal `status` tells the client the call is over."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error
        touch_heartbeat(call.id, request.user.id)
        call.refresh_from_db()
        return _call_response(call, request)


class CallHistoryView(generics.ListAPIView):
    serializer_class = CallSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        expire_stale_calls(user_ids=[user.id])
        call_type = self.request.query_params.get('call_type')
        from .models import CallParticipant
        in_group = CallParticipant.objects.filter(user=user).values('call_id')
        qs = Call.objects.filter(
            models.Q(caller=user) | models.Q(callee=user) | models.Q(id__in=in_group)
        ).select_related('conversation', 'caller', 'callee').prefetch_related(
            'participants__user'
        )

        if call_type in ('voice', 'video'):
            qs = qs.filter(call_type=call_type)
        return qs

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['request'] = self.request
        return context


class CallSignalView(APIView):
    """REST fallback for WebRTC signaling (offer / answer / ICE)."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, call_id):
        call, error = _get_participant_call(request.user, call_id)
        if error:
            return error

        if call.is_group:
            return Response(
                {'detail': 'Group calls connect through LiveKit.', 'code': 'group_call'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if call.status not in ('ringing', 'active'):
            return Response(
                {'detail': 'Call is not active.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = CallSignalSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        signal_type = serializer.validated_data['signal_type']
        payload = (
            serializer.validated_data.get('sdp')
            if signal_type in ('offer', 'answer')
            else serializer.validated_data.get('candidate')
        )

        touch_heartbeat(call.id, request.user.id)
        broadcast_call_signal(call.id, request.user.id, signal_type, payload)
        return Response({'detail': 'Signal sent.'})


class IceServersView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        servers, ttl = get_ice_servers_for_user(request.user)
        return Response({
            'ice_servers': servers,
            'ttl': ttl,
            'audio': get_call_audio_config(),
        })


# --- Appended from media_views.py ---

import secrets
from datetime import timedelta


def _generate_upload_token():
    return secrets.token_urlsafe(32)


class MediaUploadUrlView(APIView):
    """Reserve a media upload slot and return a tokenized upload URL."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = MediaUploadUrlSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        media = Media.objects.create(
            owner=request.user,
            media_type=serializer.validated_data['media_type'],
            file_name=serializer.validated_data['file_name'],
            mime_type=serializer.validated_data['mime_type'],
            file_size=serializer.validated_data['file_size'],
            upload_token=_generate_upload_token(),
            expires_at=timezone.now() + timedelta(minutes=15),
        )

        from .direct_upload import direct_uploads_enabled, reserve_direct_upload

        # With Spaces, the bytes go straight to the bucket (see
        # chats/direct_upload.py): nginx's body limit no longer applies.
        if direct_uploads_enabled():
            try:
                ticket = reserve_direct_upload(media)
            except Exception:
                logger.exception('Could not pre-sign upload %s; using token upload', media.id)
            else:
                return Response(
                    {'media_id': str(media.id), **ticket},
                    status=status.HTTP_201_CREATED,
                )

        upload_path = reverse('media-upload-binary', kwargs={'media_id': media.id})
        upload_url = request.build_absolute_uri(upload_path)

        return Response(
            {
                'media_id': str(media.id),
                'upload_url': upload_url,
                'upload_token': media.upload_token,
                'method': 'PUT',
                'upload_mode': 'form',
                'expires_at': media.expires_at,
            },
            status=status.HTTP_201_CREATED,
        )


class MediaBinaryUploadView(APIView):
    """Upload binary file using the token from upload-url."""

    permission_classes = [permissions.AllowAny]
    parser_classes = [MultiPartParser, FormParser]

    def put(self, request, media_id):
        return self._handle_upload(request, media_id)

    def post(self, request, media_id):
        return self._handle_upload(request, media_id)

    def _handle_upload(self, request, media_id):
        token = request.headers.get('X-Upload-Token') or request.data.get('upload_token')
        if not token:
            return Response(
                {'detail': 'Upload token is required.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        try:
            media = Media.objects.get(id=media_id, upload_token=token, status='pending')
        except Media.DoesNotExist:
            return Response(
                {'detail': 'Invalid or expired upload.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if media.expires_at < timezone.now():
            media.status = 'failed'
            media.save(update_fields=['status'])
            return Response(
                {'detail': 'Upload URL has expired.'},
                status=status.HTTP_410_GONE,
            )

        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            return Response(
                {'detail': 'File is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if uploaded_file.size > media.file_size:
            return Response(
                {'detail': 'Uploaded file exceeds declared size.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        media.file = uploaded_file
        media.file_size = uploaded_file.size
        media.mime_type = uploaded_file.content_type or media.mime_type
        media.save(update_fields=['file', 'file_size', 'mime_type'])

        return Response(
            {
                'media_id': str(media.id),
                'detail': 'File uploaded successfully. Call /api/media/complete/ to finalize.',
            }
        )


class MediaCompleteView(APIView):
    """Finalize upload and optionally send as a chat message."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = MediaCompleteSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        media = serializer.validated_data['media']
        chat_id = serializer.validated_data.get('chat_id')
        caption = serializer.validated_data.get('caption', '')
        # Checked before anything changes, so a bad album is a clean 400.
        album = album_fields(request.data)

        # The bytes may have gone straight to the bucket, past every check:
        # make sure they're there and within limits before a message
        # points at them.
        from .direct_upload import UploadProblem, confirm_upload
        try:
            confirm_upload(media)
        except UploadProblem as problem:
            return Response(problem.as_response_data(), status=problem.http_status)

        media.status = 'ready'
        media.completed_at = timezone.now()
        media.save(update_fields=['status', 'completed_at'])

        message_data = None
        if chat_id:
            try:
                participant = ConversationParticipant.objects.select_related(
                    'conversation'
                ).get(user=request.user, conversation_id=chat_id)
            except ConversationParticipant.DoesNotExist:
                return Response(
                    {'detail': 'Not a participant.'}, status=status.HTTP_403_FORBIDDEN
                )

            blocked_response = guard_message_send(request, participant.conversation)
            if blocked_response:
                return blocked_response

            from .chat_permissions import check_chat_media_permission
            media_allowed, media_err = check_chat_media_permission(chat_id, request.user.id)
            if not media_allowed:
                return Response({"detail": media_err}, status=status.HTTP_403_FORBIDDEN)

            msg = Message.objects.create(
                conversation_id=chat_id,
                sender=request.user,
                content=caption,
                message_type=media.media_type,
                attachment=media.file,
                attachment_name=media.file_name,
                attachment_mime_type=media.mime_type,
                attachment_size=media.file_size,
                attachment_thumbnail=serializer.validated_data.get('thumbnail', ''),
                media=media,
                **MediaCompleteSerializer.audio_fields(
                    serializer.validated_data, media.media_type
                ),
                **album,
            )
            Conversation.objects.filter(id=chat_id).update(updated_at=timezone.now())
            ConversationParticipant.objects.filter(conversation_id=chat_id).exclude(
                user=request.user
            ).update(unread_count=F('unread_count') + 1, deleted_at=None)
            broadcast_chat_message(chat_id, msg)
            message_data = MessageSerializer(msg, context={'request': request}).data

        return Response(
            {
                'media': MediaSerializer(media, context={'request': request}).data,
                'message': message_data,
            }
        )


class MediaDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, media_id):
        try:
            media = Media.objects.get(id=media_id)
        except Media.DoesNotExist:
            return Response(
                {'detail': 'Media not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if media.owner != request.user and not self._can_access_via_chat(request.user, media):
            return Response(
                {'detail': 'Not allowed.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if media.status == 'failed':
            return Response(
                {'detail': 'Media upload failed or expired.'},
                status=status.HTTP_410_GONE,
            )

        return Response(MediaSerializer(media, context={'request': request}).data)

    def delete(self, request, media_id):
        try:
            media = Media.objects.get(id=media_id)
        except Media.DoesNotExist:
            return Response(
                {'detail': 'Media not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if media.owner != request.user:
            return Response(
                {'detail': 'Not allowed.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if media.messages.exists():
            return Response(
                {'detail': 'Cannot delete media already sent in a chat.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Sealed into a time capsule: the capsule names it by id in its JSON
        # rather than by foreign key, but it has been sent all the same.
        if Message.objects.filter(
            message_type='capsule', sender=request.user, content__contains=str(media.id)
        ).exists():
            return Response(
                {'detail': 'Cannot delete media sealed in a time capsule.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if media.file:
            media.file.delete(save=False)
        media.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _can_access_via_chat(self, user, media):
        return Message.objects.filter(media=media).filter(
            conversation__participants=user
        ).exists()


class MediaDownloadView(APIView):
    """Download ready media file."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, media_id):
        try:
            media = Media.objects.get(id=media_id, status='ready')
        except Media.DoesNotExist:
            return Response(
                {'detail': 'Media not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if media.owner != request.user:
            has_access = Message.objects.filter(media=media).filter(
                conversation__participants=request.user
            ).exists()
            if not has_access:
                return Response(
                    {'detail': 'Not allowed.'},
                    status=status.HTTP_403_FORBIDDEN,
                )

        if media.purged_at is not None:
            return _media_gone_response(media.purged_at)
        mine = Message.objects.filter(media=media, conversation__participants=request.user)
        if mine.exists() and not mine.exclude(clearances__user=request.user).exists():
            # Every message of it this person can see, they cleared.
            return _media_cleared_response()
        if not media.file:
            return Response(
                {'detail': 'File not available.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        inline = _inline_response(request, media.file, media.mime_type, media.file_name)
        if inline is not None:
            return inline
        return FileResponse(
            media.file.open('rb'),
            as_attachment=True,
            filename=media.file_name,
            content_type=media.mime_type or 'application/octet-stream',
        )


# --- Appended from search_views.py ---

SEARCH_LIMIT = 20
MESSAGE_SEARCH_LIMIT = 30
User = get_user_model()

SEARCH_LIMIT = 20
MESSAGE_SEARCH_LIMIT = 30


def get_query_param(request):
    return (request.query_params.get("q") or request.query_params.get("search") or "").strip()


def search_users_queryset(user, query):
    if not query:
        return User.objects.none()
    hidden_ids = blocked_user_ids(user)

    clean_query = query.strip()
    digits = re.sub(r"\D", "", clean_query)
    search_filter = (
        models.Q(display_name__icontains=clean_query)
        | models.Q(full_name__icontains=clean_query)
        | models.Q(exi_id__icontains=clean_query)
        | models.Q(username__icontains=clean_query)
    )
    if len(digits) >= 6:
        search_filter |= models.Q(phone__icontains=clean_query)
        if len(digits) >= 10:
            search_filter |= models.Q(phone__endswith=digits[-10:])

    return (
        User.objects.filter(search_filter)
        .filter(is_active=True)
        # Respect the "discoverable in search" privacy control. Users who have
        # never opened privacy settings have no row yet and stay searchable.
        .exclude(privacy_settings__searchable=False)
        .exclude(id=user.id)
        .exclude(id__in=hidden_ids)[:SEARCH_LIMIT]
    )


def search_chats_queryset(user, query="", filter_type="all"):
    queryset = ConversationParticipant.objects.filter(
        user=user,
        deleted_at__isnull=True,
        is_archived=False,
    ).select_related("conversation").order_by("-conversation__updated_at")

    norm_filter = str(filter_type or "all").lower().strip()
    if norm_filter == "unread":
        queryset = queryset.filter(unread_count__gt=0)
    elif norm_filter == "groups":
        queryset = queryset.filter(conversation__type="group")
    elif norm_filter in ("photos", "photo", "image", "images"):
        queryset = queryset.filter(
            conversation__messages__message_type="image"
        )
    elif norm_filter in ("videos", "video"):
        queryset = queryset.filter(
            conversation__messages__message_type="video"
        )

    if not query:
        if norm_filter in ("unread", "groups", "photos", "videos", "photo", "video", "image"):
            return queryset.distinct()[:SEARCH_LIMIT]
        return queryset.none()

    q_filter = (
        models.Q(conversation__participants__display_name__icontains=query)
        | models.Q(conversation__participants__full_name__icontains=query)
        | models.Q(conversation__participants__username__icontains=query)
        | models.Q(conversation__participants__exi_id__icontains=query)
        | models.Q(conversation__messages__content__icontains=query)
        | models.Q(conversation__messages__attachment_name__icontains=query)
    )

    from .group_views import _get_group_meta
    matching_group_cids = []
    user_group_parts = queryset.filter(conversation__type="group").values_list("conversation_id", flat=True)
    for cid in user_group_parts:
        meta = _get_group_meta(cid)
        if meta:
            g_name = meta.get("name") or ""
            g_desc = meta.get("description") or ""
            if query.lower() in g_name.lower() or query.lower() in g_desc.lower():
                matching_group_cids.append(cid)

    if matching_group_cids:
        q_filter |= models.Q(conversation_id__in=matching_group_cids)

    return queryset.filter(q_filter).distinct()[:SEARCH_LIMIT]


def search_messages_queryset(user, query="", filter_type="all", chat_id=None):
    from datetime import timedelta
    now = timezone.now()

    participants = ConversationParticipant.objects.filter(
        user=user,
        deleted_at__isnull=True,
    ).select_related("conversation")

    if chat_id:
        participants = participants.filter(conversation_id=chat_id)

    if not participants.exists():
        return Message.objects.none()

    norm_filter = str(filter_type or "all").lower().strip()

    if not query and norm_filter == "all":
        return Message.objects.none()

    q_filter = models.Q()
    for p in participants:
        conv_q = models.Q(conversation_id=p.conversation_id) & (
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=now)
        )
        if p.cleared_at:
            conv_q &= models.Q(created_at__gt=p.cleared_at)
        q_filter |= conv_q

    type_filter = models.Q()
    if norm_filter == "unread":
        type_filter = ~models.Q(sender=user) & ~models.Q(status="read")
    elif norm_filter == "groups":
        type_filter = models.Q(conversation__type="group")
    elif norm_filter in ("photos", "photo", "image", "images"):
        type_filter = (
            models.Q(message_type="image")
            | models.Q(attachment_mime_type__startswith="image/")
            | models.Q(media__media_type="image")
        )
    elif norm_filter in ("videos", "video"):
        type_filter = (
            models.Q(message_type="video")
            | models.Q(attachment_mime_type__startswith="video/")
            | models.Q(media__media_type="video")
        )
    elif norm_filter in ("files", "documents", "document"):
        type_filter = (
            models.Q(message_type="document")
            | models.Q(attachment_mime_type__startswith="application/")
            | models.Q(attachment_mime_type__startswith="text/")
            | models.Q(media__media_type="document")
        )

    qs = Message.objects.filter(q_filter).filter(type_filter)

    if query:
        qs = qs.filter(
            models.Q(content__icontains=query)
            | models.Q(attachment_name__icontains=query)
            | models.Q(sender__display_name__icontains=query)
            | models.Q(sender__username__icontains=query)
        )

    return qs.select_related("sender", "conversation").order_by("-created_at")[:MESSAGE_SEARCH_LIMIT]


def search_files_queryset(user, query="", filter_type="all", chat_id=None):
    from datetime import timedelta
    now = timezone.now()

    participants = ConversationParticipant.objects.filter(
        user=user,
        deleted_at__isnull=True,
    ).select_related("conversation")

    if chat_id:
        participants = participants.filter(conversation_id=chat_id)

    if not participants.exists():
        return Message.objects.none()

    q_filter = models.Q()
    for p in participants:
        conv_q = models.Q(conversation_id=p.conversation_id) & (
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=now)
        )
        if p.cleared_at:
            conv_q &= models.Q(created_at__gt=p.cleared_at)
        q_filter |= conv_q

    media_filter = (
        (models.Q(attachment__isnull=False) & ~models.Q(attachment=""))
        | models.Q(attachment_name__gt="")
        | models.Q(media__isnull=False)
        | models.Q(message_type__in=["image", "video", "document", "audio", "voice"])
    )

    norm_filter = str(filter_type or "all").lower().strip()
    if norm_filter in ("photos", "photo", "image", "images"):
        media_filter &= (
            models.Q(message_type="image")
            | models.Q(attachment_mime_type__startswith="image/")
            | models.Q(media__media_type="image")
        )
    elif norm_filter in ("videos", "video"):
        media_filter &= (
            models.Q(message_type="video")
            | models.Q(attachment_mime_type__startswith="video/")
            | models.Q(media__media_type="video")
        )
    elif norm_filter in ("files", "documents", "document"):
        media_filter &= (
            models.Q(message_type="document")
            | models.Q(attachment_mime_type__startswith="application/")
            | models.Q(attachment_mime_type__startswith="text/")
            | models.Q(media__media_type="document")
        )

    if norm_filter == "groups":
        media_filter &= models.Q(conversation__type="group")

    if norm_filter == "unread":
        media_filter &= ~models.Q(sender=user) & ~models.Q(status="read")

    qs = (
        Message.objects.filter(q_filter).filter(media_filter)
        # Not files this person removed for themselves.
        .exclude(Exists(MessageClearance.objects.filter(message_id=OuterRef('pk'), user=user)))
    )

    if query:
        qs = qs.filter(
            models.Q(content__icontains=query)
            | models.Q(attachment_name__icontains=query)
            | models.Q(sender__display_name__icontains=query)
            | models.Q(sender__username__icontains=query)
            | models.Q(media__file_name__icontains=query)
        )

    return qs.select_related("sender", "conversation", "media").order_by("-created_at")[:MESSAGE_SEARCH_LIMIT]


def serialize_search_file_result(msg, request=None):
    from django.urls import reverse
    download_url = None
    if msg.media_id and getattr(msg, "media", None) and msg.media.status == "ready":
        try:
            path = reverse("media-download", kwargs={"media_id": msg.media_id})
            download_url = request.build_absolute_uri(path) if request else path
        except Exception:
            download_url = None
    elif msg.attachment:
        try:
            path = reverse("message-attachment-download", kwargs={"message_id": msg.id})
            download_url = request.build_absolute_uri(path) if request else path
        except Exception:
            try:
                download_url = request.build_absolute_uri(msg.attachment.url) if request else msg.attachment.url
            except Exception:
                download_url = None

    ftype = "file"
    mime = msg.attachment_mime_type or (msg.media.mime_type if getattr(msg, "media", None) else "") or ""
    if msg.message_type == "image" or mime.startswith("image/"):
        ftype = "photo"
    elif msg.message_type == "video" or mime.startswith("video/"):
        ftype = "video"
    elif msg.message_type in ("audio", "voice") or mime.startswith("audio/"):
        ftype = "audio"
    elif msg.message_type == "document" or mime.startswith("application/") or mime.startswith("text/"):
        ftype = "document"

    chat_name = "Chat"
    if msg.conversation.type == "group":
        from .group_views import _get_group_meta
        meta = _get_group_meta(msg.conversation_id)
        if meta and meta.get("name"):
            chat_name = meta["name"]
        else:
            chat_name = "Group Chat"
    else:
        if request and request.user.is_authenticated:
            other = msg.conversation.participants.exclude(id=request.user.id).first()
            if other:
                chat_name = getattr(other, "display_name", "") or other.username
        else:
            chat_name = getattr(msg.sender, "display_name", "") or msg.sender.username

    file_name = msg.attachment_name or ""
    if not file_name and msg.attachment:
        file_name = os.path.basename(msg.attachment.name)
    if not file_name and getattr(msg, "media", None):
        file_name = msg.media.file_name or ""
    if not file_name:
        file_name = f"{ftype}_{str(msg.id)[:8]}"

    file_size = msg.attachment_size or 0
    if not file_size and msg.attachment:
        try:
            file_size = msg.attachment.size
        except Exception:
            file_size = 0

    return {
        "id": str(msg.id),
        "message_id": str(msg.id),
        "conversation_id": str(msg.conversation_id),
        "chat_id": str(msg.conversation_id),
        "chat_name": chat_name,
        "is_group": msg.conversation.type == "group",
        "sender_id": msg.sender_id,
        "sender_name": getattr(msg.sender, "display_name", "") or msg.sender.username,
        "sender_username": msg.sender.username,
        "type": ftype,
        "file_name": file_name,
        "mime_type": mime,
        "size": file_size,
        "url": download_url,
        "thumbnail_url": download_url if ftype in ("photo", "video") else None,
        "caption": msg.content or "",
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
    }


def chat_id_param(request):
    """?chat_id= as a UUID, None when left out; a 400 when it isn't one."""
    import uuid

    from rest_framework.exceptions import ValidationError

    raw = (request.query_params.get("chat_id") or "").strip()
    try:
        return uuid.UUID(raw) if raw else None
    except ValueError:
        raise ValidationError({"chat_id": ["This is not a valid chat ID."]})


class SearchUsersAPIView(APIView):
    """Search users by display name, full name, or EXI ID."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        query = get_query_param(request)
        users = list(search_users_queryset(request.user, query))
        return Response(
            {
                "query": query,
                "count": len(users),
                "results": PublicProfileSerializer(users, many=True).data,
            }
        )


class SearchChatsAPIView(APIView):
    """Search chats by participant or message content."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        query = get_query_param(request)
        f = request.query_params.get("filter") or request.query_params.get("type") or "all"
        chats = list(search_chats_queryset(request.user, query, filter_type=f))
        return Response(
            {
                "query": query,
                "filter": f,
                "count": len(chats),
                "results": RecentConversationSerializer(chats, many=True, context={"request": request}).data,
            }
        )


class SearchMessagesView(APIView):
    """Search messages across all chats or within one chat."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        query = get_query_param(request)
        chat_id = chat_id_param(request)
        f = request.query_params.get("filter") or request.query_params.get("type") or "all"

        if chat_id and not ConversationParticipant.objects.filter(
            user=request.user,
            conversation_id=chat_id,
            deleted_at__isnull=True,
        ).exists():
            return Response(
                {"detail": "Conversation not found."},
                status=404,
            )

        messages = list(search_messages_queryset(request.user, query, filter_type=f, chat_id=chat_id))
        return Response(
            {
                "query": query,
                "filter": f,
                "chat_id": chat_id,
                "count": len(messages),
                "results": MessageSearchResultSerializer(
                    messages,
                    many=True,
                    context={"request": request},
                ).data,
            }
        )


class SearchFilesView(APIView):
    """Search files and media (photos, videos, documents, audio) across chats."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        query = get_query_param(request)
        chat_id = chat_id_param(request)
        file_type = request.query_params.get("type") or request.query_params.get("filter") or "all"
        files = list(search_files_queryset(request.user, query, filter_type=file_type, chat_id=chat_id))
        return Response({
            "query": query,
            "filter": file_type,
            "type": file_type,
            "count": len(files),
            "results": [serialize_search_file_result(f, request) for f in files],
        })


class UnifiedSearchView(APIView):
    """
    Search chats, messages, files with quick filter pills:
    - Search input placeholder: "Search chats, messages, files"
    - Quick filter pills: Unread, Groups, Photos, Videos (and All)

    GET /api/search/?q=...&filter=...
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        query = get_query_param(request)
        chat_id = chat_id_param(request)
        raw_filter = request.query_params.get("filter") or request.query_params.get("type") or request.query_params.get("tab") or "all"
        active_filter = str(raw_filter).lower().strip()
        if active_filter not in ("all", "unread", "groups", "photos", "videos", "photo", "video", "image", "images", "files", "documents"):
            active_filter = "all"

        canonical_filter = "all"
        if active_filter in ("photos", "photo", "image", "images"):
            canonical_filter = "photos"
        elif active_filter in ("videos", "video"):
            canonical_filter = "videos"
        elif active_filter == "groups":
            canonical_filter = "groups"
        elif active_filter == "unread":
            canonical_filter = "unread"
        elif active_filter in ("files", "documents"):
            canonical_filter = "files"

        # Querysets for the active filter
        chats_qs = search_chats_queryset(request.user, query, filter_type=canonical_filter)
        messages_qs = search_messages_queryset(request.user, query, filter_type=canonical_filter, chat_id=chat_id)
        files_qs = search_files_queryset(request.user, query, filter_type=canonical_filter, chat_id=chat_id)
        users_qs = search_users_queryset(request.user, query) if canonical_filter in ("all", "chats") else User.objects.none()

        chats_list = list(chats_qs)
        messages_list = list(messages_qs)
        files_list = list(files_qs)
        users_list = list(users_qs)

        serialized_chats = RecentConversationSerializer(chats_list, many=True, context={"request": request}).data
        serialized_messages = MessageSearchResultSerializer(messages_list, many=True, context={"request": request}).data
        serialized_files = [serialize_search_file_result(f, request) for f in files_list]
        serialized_users = PublicProfileSerializer(users_list, many=True, context={"request": request}).data

        # Calculate pill counts
        if query:
            count_unread = len(search_chats_queryset(request.user, query, "unread")) + len(search_messages_queryset(request.user, query, "unread"))
            count_groups = len(search_chats_queryset(request.user, query, "groups"))
            count_photos = len(search_files_queryset(request.user, query, "photos"))
            count_videos = len(search_files_queryset(request.user, query, "videos"))
        else:
            count_unread = ConversationParticipant.objects.filter(
                user=request.user, deleted_at__isnull=True, is_archived=False, unread_count__gt=0
            ).count()
            count_groups = ConversationParticipant.objects.filter(
                user=request.user, deleted_at__isnull=True, conversation__type="group"
            ).count()
            user_cids = ConversationParticipant.objects.filter(
                user=request.user, deleted_at__isnull=True
            ).values_list("conversation_id", flat=True)
            count_photos = Message.objects.filter(
                conversation_id__in=user_cids, message_type="image"
            ).count()
            count_videos = Message.objects.filter(
                conversation_id__in=user_cids, message_type="video"
            ).count()

        total_matching = len(chats_list) + len(messages_list) + len(files_list)

        filter_pills = [
            {"id": "all", "label": "All", "count": total_matching, "is_active": canonical_filter == "all"},
            {"id": "unread", "label": "Unread", "count": count_unread, "is_active": canonical_filter == "unread"},
            {"id": "groups", "label": "Groups", "count": count_groups, "is_active": canonical_filter == "groups"},
            {"id": "photos", "label": "Photos", "count": count_photos, "is_active": canonical_filter == "photos"},
            {"id": "videos", "label": "Videos", "count": count_videos, "is_active": canonical_filter == "videos"},
        ]

        if canonical_filter == "photos":
            focused_results = serialized_files
        elif canonical_filter == "videos":
            focused_results = serialized_files
        elif canonical_filter == "groups":
            focused_results = serialized_chats
        elif canonical_filter == "unread":
            focused_results = serialized_chats + serialized_messages
        else:
            focused_results = serialized_chats + serialized_messages + serialized_files

        return Response({
            "query": query,
            "filter": canonical_filter,
            "placeholder": "Search chats, messages, files",
            "filter_pills": filter_pills,
            "counts": {
                "total": total_matching,
                "chats": len(chats_list),
                "messages": len(messages_list),
                "files": len(files_list),
                "unread": count_unread,
                "groups": count_groups,
                "photos": count_photos,
                "videos": count_videos,
            },
            "results": focused_results,
            "chats": {
                "count": len(chats_list),
                "results": serialized_chats,
            },
            "messages": {
                "count": len(messages_list),
                "results": serialized_messages,
            },
            "files": {
                "count": len(files_list),
                "results": serialized_files,
            },
            "users": {
                "count": len(users_list),
                "results": serialized_users,
            },
        })


# --- Appended from typing_views.py ---

from .utils import (
    TYPING_TTL_SECONDS,
    get_active_typing,
    set_typing_status,
    typing_audience,
)
User = get_user_model()


class TypingIndicatorView(APIView):
    """Start or stop typing indicator for a chat."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id):
        if not ConversationParticipant.objects.filter(
            user=request.user,
            conversation_id=chat_id,
            deleted_at__isnull=True,
        ).exists():
            return Response(
                {"detail": "Not a participant."},
                status=status.HTTP_403_FORBIDDEN,
            )

        is_typing = request.data.get("is_typing")
        if not isinstance(is_typing, bool):
            return Response(
                {"detail": "is_typing must be true or false."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        activity = request.data.get("activity")
        set_typing_status(chat_id, request.user.id, is_typing, activity)

        return Response(
            {
                "detail": "Typing status updated.",
                "chat_id": str(chat_id),
                "user_id": request.user.id,
                "is_typing": is_typing,
                "ttl": TYPING_TTL_SECONDS,
            }
        )

    def get(self, request, chat_id):
        if not ConversationParticipant.objects.filter(
            user=request.user,
            conversation_id=chat_id,
            deleted_at__isnull=True,
        ).exists():
            return Response(
                {"detail": "Not a participant."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Only typers whose privacy (and blocks) let this viewer see them.
        active = {
            uid: activity
            for uid, activity in get_active_typing(chat_id).items()
            if uid != request.user.id
            and request.user.id in typing_audience(chat_id, uid)
        }
        users = User.objects.filter(id__in=list(active))
        typing_users = PublicProfileSerializer(
            users, many=True, context={"request": request}
        ).data
        for person in typing_users:
            person["activity"] = active.get(person.get("id"), "typing")

        return Response(
            {
                "chat_id": str(chat_id),
                "count": len(typing_users),
                "ttl": TYPING_TTL_SECONDS,
                "typing_users": typing_users,
            }
        )


# --- Notifications (in-app + badge) ---

from .models import Notification
from .serializers import NotificationSerializer
from .utils import (
    broadcast_badge_update,
    get_badge_count,
    get_notification_unread_count,
)


class NotificationListView(generics.ListAPIView):
    """List in-app notifications for the authenticated user."""

    serializer_class = NotificationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = Notification.objects.filter(recipient=self.request.user).select_related(
            "sender", "conversation", "message"
        )
        unread_only = self.request.query_params.get("unread", "").lower() in (
            "1",
            "true",
            "yes",
        )
        if unread_only:
            qs = qs.filter(is_read=False)
        return qs


class NotificationBadgeView(APIView):
    """App badge + notification unread counts."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        badge = get_badge_count(request.user)
        return Response(
            {
                "badge_count": badge,
                "unread_count": badge,
                "notification_unread_count": get_notification_unread_count(request.user),
            }
        )


class MarkNotificationReadView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, notification_id):
        try:
            notification = Notification.objects.get(
                id=notification_id, recipient=request.user
            )
        except Notification.DoesNotExist:
            return Response(
                {"detail": "Notification not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not notification.is_read:
            notification.is_read = True
            notification.save(update_fields=["is_read"])

        badge = get_badge_count(request.user)
        return Response(
            {
                "detail": "Notification marked as read.",
                "notification": NotificationSerializer(notification).data,
                "badge_count": badge,
                "notification_unread_count": get_notification_unread_count(request.user),
            }
        )


#: Most ids one bulk request may name; the app keeps at most 200 rows.
NOTIFICATION_BATCH_LIMIT = 500


class _NotificationScopeError(ValueError):
    pass


def _notification_scope(user, data):
    """The rows a bulk notification request is about.

    ``ids``: exactly these rows (the ones the user saw). ``before``: every
    row created at or before this ISO time, which also reaches rows the
    device never loaded but never one that arrived after the user looked.
    Given both, a row matching either is in scope. Given neither, every
    row is. ``types`` narrows to those ``notification_type`` values;
    ``read_only`` to rows already read. Always only the user's own.
    """
    from django.db.models import Q
    from django.utils.dateparse import parse_datetime
    from django.utils import timezone as dj_tz
    import datetime as _dt

    data = data if hasattr(data, "get") else {}
    qs = Notification.objects.filter(recipient=user)

    raw_ids = data.get("ids")
    ids = None
    if raw_ids is not None:
        if not isinstance(raw_ids, (list, tuple)):
            raise _NotificationScopeError("ids must be a list.")
        if len(raw_ids) > NOTIFICATION_BATCH_LIMIT:
            raise _NotificationScopeError(
                f"At most {NOTIFICATION_BATCH_LIMIT} ids per request."
            )
        ids = set()
        for raw in raw_ids:
            try:
                ids.add(uuid.UUID(str(raw)))
            except (TypeError, ValueError):
                # A row this server never issued (a local placeholder) is
                # simply not here; it must not fail the rest of the batch.
                continue

    before = None
    raw_before = data.get("before")
    if raw_before not in (None, ""):
        before = parse_datetime(str(raw_before))
        if before is None:
            raise _NotificationScopeError("before must be an ISO 8601 time.")
        if dj_tz.is_naive(before):
            before = dj_tz.make_aware(before, _dt.timezone.utc)

    if ids is not None or before is not None:
        match = Q(pk__in=[])
        if ids:
            match |= Q(pk__in=ids)
        if before is not None:
            match |= Q(created_at__lte=before)
        qs = qs.filter(match)

    raw_types = data.get("types")
    if raw_types:
        if isinstance(raw_types, str):
            raw_types = [raw_types]
        valid = {t for t, _ in Notification.NOTIFICATION_TYPES}
        types = [t for t in raw_types if t in valid]
        if not types:
            raise _NotificationScopeError("No known notification types given.")
        qs = qs.filter(notification_type__in=types)

    read_only = str(data.get("read_only", "")).lower() in ("1", "true", "yes")
    if read_only:
        qs = qs.filter(is_read=True)
    return qs


def _broadcast_notification_sync(user_id, event_type, payload, badge_count):
    """Tells the user's other devices, so their lists follow this one."""
    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer

    layer = get_channel_layer()
    if layer is None:
        return
    async_to_sync(layer.group_send)(
        f"user_calls_{user_id}",
        {
            "type": "notification_event",
            "event_type": event_type,
            "payload": payload,
            "badge_count": badge_count,
        },
    )
    broadcast_badge_update(user_id, badge_count)


class MarkAllNotificationsReadView(APIView):
    """``POST notifications/read-all/``: marks unread rows read.

    An empty body marks every row (as it always has); ``ids`` / ``before``
    / ``types`` narrow it, see :func:`_notification_scope`.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        try:
            scope = _notification_scope(request.user, request.data)
        except _NotificationScopeError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            target = scope.filter(is_read=False)
            ids = [str(pk) for pk in target.values_list("pk", flat=True)[:NOTIFICATION_BATCH_LIMIT]]
            updated = target.update(is_read=True)

        badge = get_badge_count(request.user)
        unread = get_notification_unread_count(request.user)
        if updated:
            transaction.on_commit(
                lambda: _broadcast_notification_sync(
                    request.user.id,
                    "notifications_read",
                    {"ids": ids, "all": updated > len(ids), "notification_unread_count": unread},
                    badge,
                )
            )
        return Response(
            {
                "detail": "Notifications marked as read.",
                "updated": updated,
                "badge_count": badge,
                "notification_unread_count": unread,
            }
        )


class ClearNotificationsView(APIView):
    """``POST notifications/clear/``: deletes rows in bulk.

    Scoped like read-all (``ids`` / ``before`` / ``types`` / ``read_only``);
    an empty body clears everything. Idempotent: rows already gone just
    aren't counted, so a retried request is safe.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        try:
            scope = _notification_scope(request.user, request.data)
        except _NotificationScopeError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            ids = [str(pk) for pk in scope.values_list("pk", flat=True)[:NOTIFICATION_BATCH_LIMIT]]
            cleared, _ = scope.delete()

        badge = get_badge_count(request.user)
        unread = get_notification_unread_count(request.user)
        if cleared:
            transaction.on_commit(
                lambda: _broadcast_notification_sync(
                    request.user.id,
                    "notifications_cleared",
                    {"ids": ids, "all": cleared > len(ids), "notification_unread_count": unread},
                    badge,
                )
            )
        return Response(
            {
                "detail": "Notifications cleared.",
                "cleared": cleared,
                "badge_count": badge,
                "notification_unread_count": unread,
            }
        )


class DeleteNotificationView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, notification_id):
        deleted, _ = Notification.objects.filter(
            id=notification_id, recipient=request.user
        ).delete()
        if not deleted:
            return Response(
                {"detail": "Notification not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        badge = get_badge_count(request.user)
        _broadcast_notification_sync(
            request.user.id,
            "notifications_cleared",
            {
                "ids": [str(notification_id)],
                "all": False,
                "notification_unread_count": get_notification_unread_count(request.user),
            },
            badge,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


# --- Nice-to-Have Features ---

from .models import MessageReaction, StarredMessage, MessageDraft
from .serializers import MessageReactionSerializer, StarredMessageSerializer, MessageDraftSerializer

class MessageReactionView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, message_id):
        reaction = request.data.get('reaction')
        if not reaction:
            return Response({"detail": "reaction is required."}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            msg = Message.objects.get(id=message_id)
        except Message.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)

        if not ConversationParticipant.objects.filter(user=request.user, conversation=msg.conversation).exists():
            return Response(status=status.HTTP_403_FORBIDDEN)

        if len(reaction) > 50:
            return Response({"detail": "reaction is too long."}, status=status.HTTP_400_BAD_REQUEST)

        # One reaction per person, as in every major messenger: a new one
        # replaces theirs. Done under a lock on the message so two quick
        # taps can't leave two reactions behind.
        with transaction.atomic():
            Message.objects.select_for_update().filter(id=msg.id).first()
            replaced = list(
                MessageReaction.objects.filter(message=msg, user=request.user)
                .exclude(reaction=reaction)
                .values_list("reaction", flat=True)
            )
            MessageReaction.objects.filter(
                message=msg, user=request.user, reaction__in=replaced
            ).delete()
            obj, created = MessageReaction.objects.get_or_create(
                message=msg,
                user=request.user,
                reaction=reaction
            )

        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        channel_layer = get_channel_layer()
        for old in replaced:
            async_to_sync(channel_layer.group_send)(
                f"chat_{msg.conversation_id}",
                {
                    "type": "reaction_update",
                    "message_id": str(msg.id),
                    "user_id": request.user.id,
                    "reaction": old,
                    "action": "remove"
                }
            )
        async_to_sync(channel_layer.group_send)(
            f"chat_{msg.conversation_id}",
            {
                "type": "reaction_update",
                "message_id": str(msg.id),
                "user_id": request.user.id,
                "reaction": reaction,
                "action": "add"
            }
        )
        
        return Response(MessageReactionSerializer(obj).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    def delete(self, request, message_id):
        reaction = request.query_params.get('reaction')
        if not reaction:
            return Response({"detail": "reaction is required in query params."}, status=status.HTTP_400_BAD_REQUEST)
        
        deleted, _ = MessageReaction.objects.filter(message_id=message_id, user=request.user, reaction=reaction).delete()
        if deleted:
            try:
                msg = Message.objects.get(id=message_id)
                from channels.layers import get_channel_layer
                from asgiref.sync import async_to_sync
                channel_layer = get_channel_layer()
                async_to_sync(channel_layer.group_send)(
                    f"chat_{msg.conversation_id}",
                    {
                        "type": "reaction_update",
                        "message_id": str(msg.id),
                        "user_id": request.user.id,
                        "reaction": reaction,
                        "action": "remove"
                    }
                )
            except Message.DoesNotExist:
                pass
        return Response(status=status.HTTP_204_NO_CONTENT)


# ============================================================
# PRIVATE NOTES FOR A SPECIFIC CHAT
# ============================================================

class ChatPrivateNoteView(APIView):
    """
    Private notes visible only to the author — never shared with other participants.

    GET    /api/chats/<chat_id>/notes/                 — your notes in this chat
    POST   /api/chats/<chat_id>/notes/                 — {"content", "message_id"?}
           With message_id: writes your note on that message (201 new,
           200 rewritten; 409 when the chat already has its 2 notes).
           Without: a note on the chat itself.
    PATCH  /api/chats/<chat_id>/notes/<note_id>/       — edit a note
    DELETE /api/chats/<chat_id>/notes/<note_id>/       — delete a note
    DELETE /api/chats/<chat_id>/notes/?message_id=<id> — delete a message's note
    """
    permission_classes = [permissions.IsAuthenticated]

    def _check_participant(self, request, chat_id):
        return ConversationParticipant.objects.filter(
            user=request.user,
            conversation_id=chat_id,
            deleted_at__isnull=True,
        ).exists()

    @staticmethod
    def _uuid(value):
        try:
            return uuid.UUID(str(value))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _content(request):
        from .private_notes import MAX_LENGTH

        content = (request.data.get("content") or "").strip()
        if not content:
            return None, Response({"detail": "content is required."}, status=status.HTTP_400_BAD_REQUEST)
        if len(content) > MAX_LENGTH:
            return None, Response(
                {"detail": f"Note must be {MAX_LENGTH} characters or fewer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return content, None

    def get(self, request, chat_id, note_id=None):
        if not self._check_participant(request, chat_id):
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        from .private_notes import get_note, list_notes
        if note_id:
            key = self._uuid(note_id)
            note = get_note(request.user.id, chat_id, key) if key else None
            if not note:
                return Response({"detail": "Note not found."}, status=status.HTTP_404_NOT_FOUND)
            return Response(note)

        notes = list_notes(request.user.id, chat_id)
        return Response({"count": len(notes), "notes": notes})

    def post(self, request, chat_id, note_id=None):
        if not self._check_participant(request, chat_id):
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)
        content, error = self._content(request)
        if error is not None:
            return error

        from .private_notes import (
            MAX_PER_CHAT,
            NoteLimitReached,
            create_note,
            set_message_note,
        )

        raw_message = request.data.get("message_id")
        if raw_message in (None, ""):
            note = create_note(request.user.id, chat_id, content)
            return Response(note, status=status.HTTP_201_CREATED)

        from .models import MessageClearance

        key = self._uuid(raw_message)
        message = (
            Message.objects.filter(id=key, conversation_id=chat_id)
            .exclude(
                id__in=MessageClearance.objects.filter(
                    user=request.user, message_hidden=True
                ).values("message_id")
            )
            .first()
            if key
            else None
        )
        if message is None:
            return Response(
                {"message_id": "That message isn't in this chat."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            note, created = set_message_note(request.user.id, chat_id, message, content)
        except NoteLimitReached:
            return Response(
                {"detail": f"This chat already has {MAX_PER_CHAT} notes.", "limit": MAX_PER_CHAT},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(note, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    def patch(self, request, chat_id, note_id=None):
        if not self._check_participant(request, chat_id):
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)
        key = self._uuid(note_id)
        if not key:
            return Response({"detail": "note_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        content, error = self._content(request)
        if error is not None:
            return error

        from .private_notes import update_note
        note = update_note(request.user.id, chat_id, key, content)
        if not note:
            return Response({"detail": "Note not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(note)

    def delete(self, request, chat_id, note_id=None):
        if not self._check_participant(request, chat_id):
            return Response({"detail": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

        from .private_notes import delete_note
        if note_id:
            key = self._uuid(note_id)
            deleted = bool(key) and delete_note(request.user.id, chat_id, note_id=key)
        else:
            key = self._uuid(request.query_params.get("message_id"))
            if not key:
                return Response(
                    {"detail": "note_id or message_id is required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            deleted = delete_note(request.user.id, chat_id, message_id=key)
        if not deleted:
            return Response({"detail": "Note not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MessageStarView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, message_id):
        try:
            msg = Message.objects.get(id=message_id)
        except Message.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)

        if not ConversationParticipant.objects.filter(user=request.user, conversation=msg.conversation).exists():
            return Response(status=status.HTTP_403_FORBIDDEN)

        StarredMessage.objects.get_or_create(message=msg, user=request.user)
        return Response({"detail": "Message starred."}, status=status.HTTP_201_CREATED)

    def delete(self, request, message_id):
        StarredMessage.objects.filter(message_id=message_id, user=request.user).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StarredMessageListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = StarredMessageSerializer

    def get_queryset(self):
        return StarredMessage.objects.filter(user=self.request.user)


class MessageDraftListView(generics.ListCreateAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = MessageDraftSerializer

    def get_queryset(self):
        return MessageDraft.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class MessageDraftDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = MessageDraftSerializer

    def get_queryset(self):
        return MessageDraft.objects.filter(user=self.request.user)


class ScheduledMessageListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = MessageSerializer

    def get_queryset(self):
        return Message.objects.filter(sender=self.request.user, is_scheduled=True, status='scheduled')


class ChatLockToggleView(APIView):
    """
    POST /api/chats/<chat_id>/lock/   - Lock conversation for current user
    POST/DELETE /api/chats/<chat_id>/unlock/ - Unlock conversation for current user
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id, action="lock"):
        from .chat_lock import lock_chat, unlock_chat

        if not ConversationParticipant.objects.filter(
            user=request.user, conversation_id=chat_id, deleted_at__isnull=True
        ).exists():
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        if action == "unlock":
            state = unlock_chat(request.user.id, chat_id)
            return Response({"detail": "Chat unlocked.", "chat_id": str(chat_id), "is_locked": False, **state})

        state = lock_chat(request.user.id, chat_id)
        return Response({"detail": "Chat locked.", "chat_id": str(chat_id), "is_locked": True, **state})

    def delete(self, request, chat_id, action="unlock"):
        return self.post(request, chat_id, action="unlock")


class LockedChatsListView(APIView):
    """
    GET /api/chats/locked/ - List locked conversations (requires secret code if hide_locked_chats is active)
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .chat_lock import get_chat_lock_state, verify_secret_code

        state = get_chat_lock_state(request.user.id)
        if state["hide_locked_chats"] and state["has_secret_code"]:
            code = request.query_params.get("secret_code") or request.headers.get("X-Secret-Code")
            if not verify_secret_code(request.user.id, code):
                return Response(
                    {"detail": "Secret code required.", "secret_code_required": True},
                    status=status.HTTP_403_FORBIDDEN,
                )

        locked_ids = state["locked_chat_ids"]
        participants = (
            ConversationParticipant.objects.filter(
                user=request.user,
                deleted_at__isnull=True,
                conversation_id__in=locked_ids,
            )
            .select_related("conversation")
            .order_by("-conversation__updated_at")
            if locked_ids
            else ConversationParticipant.objects.none()
        )
        data = RecentConversationSerializer(participants, many=True, context={"request": request}).data
        return Response({"count": len(data), "locked_chats": data, **state})


class ChatLockSecretCodeView(APIView):
    """
    GET/POST/PATCH/DELETE /api/chats/lock/secret-code/
    Configure Secret Code and 'hide locked conversations' toggle.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .chat_lock import get_chat_lock_state

        state = get_chat_lock_state(request.user.id)
        return Response({
            "has_secret_code": state["has_secret_code"],
            "hide_locked_chats": state["hide_locked_chats"],
            "locked_count": len(state["locked_chat_ids"]),
        })

    def post(self, request):
        from .chat_lock import set_secret_code

        code = request.data.get("secret_code")
        hide = request.data.get("hide_locked_chats")
        state, err = set_secret_code(request.user.id, secret_code=code, hide_locked_chats=hide)
        if err:
            return Response({"detail": err}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"detail": "Secret code updated.", **state})

    patch = post

    def delete(self, request):
        from .chat_lock import clear_secret_code

        code = request.data.get("secret_code") if isinstance(request.data, dict) else None
        state, err = clear_secret_code(request.user.id, secret_code=code)
        if err:
            return Response({"detail": err}, status=status.HTTP_403_FORBIDDEN)
        return Response({"detail": "Secret code removed.", **state})


class ChatLockSecretCodeVerifyView(APIView):
    """
    POST /api/chats/lock/secret-code/verify/
    Verify secret code (e.g. from search bar) and return hidden locked conversations.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .chat_lock import get_chat_lock_state, verify_secret_code

        code = request.data.get("secret_code") or request.data.get("code") or ""
        if not verify_secret_code(request.user.id, code):
            return Response({"valid": False, "detail": "Incorrect secret code."}, status=status.HTTP_401_UNAUTHORIZED)

        state = get_chat_lock_state(request.user.id)
        locked_ids = state["locked_chat_ids"]
        participants = (
            ConversationParticipant.objects.filter(
                user=request.user,
                deleted_at__isnull=True,
                conversation_id__in=locked_ids,
            )
            .select_related("conversation")
            .order_by("-conversation__updated_at")
            if locked_ids
            else ConversationParticipant.objects.none()
        )
        data = RecentConversationSerializer(participants, many=True, context={"request": request}).data
        return Response({"valid": True, "count": len(data), "locked_chats": data})


class MessagePinView(APIView):
    """
    POST /api/chats/<chat_id>/messages/<message_id>/pin/
    POST / DELETE /api/chats/<chat_id>/messages/<message_id>/unpin/
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chat_id, message_id, action="pin"):
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        from .pinned_messages import pin_message, unpin_message

        try:
            participant = ConversationParticipant.objects.select_related("conversation").get(
                user=request.user, conversation_id=chat_id, deleted_at__isnull=True
            )
        except ConversationParticipant.DoesNotExist:
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        if participant.conversation.type == "group":
            from .group_views import _get_group_meta, _is_admin

            meta = _get_group_meta(chat_id) or {}
            perms = meta.get("permissions", {})
            if perms.get("change_group_info", "everyone") == "admins" and not _is_admin(request.user.id, meta):
                return Response(
                    {"detail": "Only group admins can pin or unpin messages."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        if not Message.objects.filter(id=message_id, conversation_id=chat_id).exists():
            return Response({"detail": "Message not found."}, status=status.HTTP_404_NOT_FOUND)

        if action == "unpin":
            records = unpin_message(chat_id, message_id)
            is_pinned = False
            detail = "Message unpinned."
            entry = None
        else:
            duration_hours = request.data.get("duration_hours")
            if duration_hours is None and request.data.get("duration_days") is not None:
                try:
                    duration_hours = float(request.data["duration_days"]) * 24
                except (TypeError, ValueError):
                    duration_hours = None
            entry, records = pin_message(chat_id, message_id, request.user.id, duration_hours=duration_hours)
            is_pinned = True
            detail = "Message pinned."

        try:
            channel_layer = get_channel_layer()
            if channel_layer is not None:
                async_to_sync(channel_layer.group_send)(
                    f"chat_{chat_id}",
                    {
                        "type": "message_pin_updated",
                        "chat_id": str(chat_id),
                        "message_id": str(message_id),
                        "is_pinned": is_pinned,
                        "pinned_by": request.user.id,
                    },
                )
        except Exception:
            pass

        return Response({
            "detail": detail,
            "chat_id": str(chat_id),
            "message_id": str(message_id),
            "is_pinned": is_pinned,
            "pin": entry,
            "pinned_count": len(records),
        })

    def delete(self, request, chat_id, message_id, action="unpin"):
        return self.post(request, chat_id, message_id, action="unpin")


class PinnedMessagesListView(APIView):
    """
    GET /api/chats/<chat_id>/pinned-messages/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chat_id):
        from .pinned_messages import get_pinned_records

        if not ConversationParticipant.objects.filter(
            user=request.user, conversation_id=chat_id, deleted_at__isnull=True
        ).exists():
            return Response({"detail": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        records = get_pinned_records(chat_id)
        msg_ids = [r["message_id"] for r in records]
        msgs_by_id = {
            str(m.id): m
            for m in Message.objects.filter(id__in=msg_ids, conversation_id=chat_id).select_related("sender", "media")
        }

        results = []
        for rec in records:
            msg = msgs_by_id.get(rec["message_id"])
            if not msg:
                continue
            item = MessageSerializer(msg, context={"request": request}).data
            item["pinned_by"] = rec.get("pinned_by")
            item["pinned_at"] = rec.get("pinned_at")
            item["pin_expires_at"] = rec.get("expires_at")
            results.append(item)

        return Response({"chat_id": str(chat_id), "count": len(results), "pinned_messages": results})
