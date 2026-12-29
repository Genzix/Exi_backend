"""What the mobile app calls: a banned person looking up their ban and asking
for a review, and a reporter sending the messages their report is about.

A banned person can't log in, so they prove the number is theirs with an SMS
code of their own (the login's refuses closed accounts).
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import OTPVerification, normalize_phone
from accounts.serializers import SendOTPSerializer
from accounts.utils import throttle_request
from chats.models import ConversationParticipant, Message, Report

from .models import BanAppeal, ReportEvidence
from .serializers import EvidenceInputSerializer, public_ban
from .services import end_expired_bans, open_ban


def _phone(data):
    return normalize_phone(str(data.get("phone") or data.get("phone_number") or ""))


def _user_with(phone):
    return get_user_model().objects.filter(phone=phone).first() if phone else None


def _slow_down(request, scope, limit):
    allowed, wait = throttle_request(request, scope, limit=limit, window_seconds=900)
    if allowed:
        return None
    return Response(
        {"detail": "Too many attempts. Try again later.", "retry_after": wait},
        status=status.HTTP_429_TOO_MANY_REQUESTS,
        headers={"Retry-After": str(wait)},
    )


class _BanOTPSerializer(SendOTPSerializer):
    """The usual SMS code, for a number whose account is banned."""

    def validate(self, data):
        phone = normalize_phone(data["email_or_phone"])
        user = _user_with(phone)
        if user is None or open_ban(user) is None:
            raise ValidationError({"phone": "No banned account with this phone number."})
        data["email_or_phone"] = phone
        return data


class BanSendOTPView(APIView):
    """POST /api/bans/send-otp/  {"phone"}"""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        slow = _slow_down(request, "ban-otp", 5)
        if slow:
            return slow
        serializer = _BanOTPSerializer(data={"email_or_phone": _phone(request.data)})
        serializer.is_valid(raise_exception=True)
        return Response(serializer.save())


def _check_code(request):
    """The user whose phone and SMS code these are, and the code's row."""
    phone = _phone(request.data)
    row = OTPVerification.objects.filter(email_or_phone=phone).first() if phone else None
    if row is None or row.expires_at < timezone.now() or row.is_locked:
        raise ValidationError({"otp": "Request a new OTP."})
    if not check_password(str(request.data.get("otp") or "").strip(), row.otp_code):
        row.attempts += 1
        row.save(update_fields=["attempts"])
        raise ValidationError({"otp": "Invalid OTP."})
    user = _user_with(phone)
    if user is None:
        raise ValidationError({"phone": "No account found with this phone number."})
    return user, row


class BanStatusView(APIView):
    """POST /api/bans/status/  {"phone", "otp"} — why, and until when.

    The code stays good for the appeal."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        slow = _slow_down(request, "ban-status", 15)
        if slow:
            return slow
        user, _ = _check_code(request)
        end_expired_bans(user)
        ban = open_ban(user)
        return Response(public_ban(ban) if ban else {"banned": False})


class BanAppealView(APIView):
    """POST /api/bans/appeal/  {"phone", "otp", "message"} — "Request a review"."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        slow = _slow_down(request, "ban-appeal", 10)
        if slow:
            return slow
        message = str(request.data.get("message") or "").strip()[:2000]
        if not message:
            raise ValidationError({"message": "Tell us why the ban should be reviewed."})
        user, code = _check_code(request)
        end_expired_bans(user)
        ban = open_ban(user)
        if ban is None:
            return Response({"banned": False})
        _, created = BanAppeal.objects.get_or_create(ban=ban, defaults={"message": message})
        if not created:
            return Response(
                {"detail": "You already asked for a review of this ban.", **public_ban(ban)},
                status=status.HTTP_409_CONFLICT,
            )
        code.delete()
        return Response(public_ban(ban), status=status.HTTP_201_CREATED)


class ReportEvidenceView(APIView):
    """
    POST /api/reports/<report_id>/evidence/
    {"messages": [{"id": "<message id>", "text": "..."}]}   up to 5, once

    Called by the reporter's app right after POST /api/chats/report/ (sent
    with its `conversation`). `text` is only used for encrypted messages,
    which the server can't read; for the rest its own copy is kept.
    """
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, report_id):
        serializer = EvidenceInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        rows = {row["id"]: row for row in serializer.validated_data["messages"]}

        report = get_object_or_404(
            Report.objects.select_for_update(), pk=report_id, reporter=request.user
        )
        if report.status != "pending":
            return Response(
                {"detail": "This report was already reviewed."}, status=status.HTTP_409_CONFLICT
            )
        if ReportEvidence.objects.filter(report=report).exists():
            return Response(
                {"detail": "Messages were already sent for this report."},
                status=status.HTTP_409_CONFLICT,
            )
        in_chat = report.conversation_id and ConversationParticipant.objects.filter(
            user=request.user, conversation_id=report.conversation_id
        ).exists()
        # Only the two people the report is about, and nothing not sent yet.
        messages = list(Message.objects.filter(
            id__in=rows,
            conversation_id=report.conversation_id,
            sender_id__in=(report.reporter_id, report.reported_user_id),
            is_scheduled=False,
        )) if in_chat else []
        if len(messages) != len(rows):
            raise ValidationError({"messages": "Some messages are not part of the reported chat."})

        ReportEvidence.objects.bulk_create([
            ReportEvidence(
                report=report,
                message_id=m.id,
                sender_id=m.sender_id,
                message_type=m.message_type,
                text=rows[m.id].get("text", "") if m.is_encrypted else m.content,
                attachment_name=m.attachment_name,
                verified=not m.is_encrypted,
                sent_at=m.created_at,
            )
            for m in messages
        ])
        return Response({"detail": "Messages added to the report.", "count": len(messages)},
                        status=status.HTTP_201_CREATED)
