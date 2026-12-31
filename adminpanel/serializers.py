import json
import uuid

from django.utils import timezone
from rest_framework import serializers

from exi_chat_backend.media_storage import file_field_url

from .models import (
    AccountFlag,
    Announcement,
    AppSettings,
    BanAppeal,
    ContentReport,
    DisabledGroup,
    PopMedia,
    ReportEvidence,
    SupportTicket,
    UserBan,
    UserWarning,
)


def person(user):
    if user is None:
        return None
    return {"id": user.id, "exi_id": user.exi_id, "display_name": user.display_name}


class BanInputSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=255)
    # Leave out for a permanent ban.
    hours = serializers.IntegerField(
        required=False, allow_null=True, min_value=1, max_value=24 * 365
    )


class ReportDecisionSerializer(serializers.Serializer):
    """{"action": "dismiss" | "warn" | "ban"} settles the report;
    {"status": ...} alone only moves it along."""

    status = serializers.ChoiceField(
        choices=["pending", "reviewed", "resolved"], required=False
    )
    action = serializers.ChoiceField(choices=["dismiss", "warn", "ban"], required=False)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=255)
    hours = serializers.IntegerField(
        required=False, allow_null=True, min_value=1, max_value=24 * 365
    )
    resolution_notes = serializers.CharField(required=False, allow_blank=True, max_length=2000)

    def validate(self, data):
        action = data.get("action")
        if action:
            data["status"] = "resolved"
        elif "status" not in data:
            raise serializers.ValidationError({"action": "Send an action or a status."})
        if action in ("warn", "ban") and not data.get("reason"):
            raise serializers.ValidationError({"reason": "Tell the user why."})
        return data


class AppealDecisionSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=["accept", "reject"])
    note = serializers.CharField(required=False, allow_blank=True, max_length=255)


class BanSerializer(serializers.ModelSerializer):
    user = serializers.SerializerMethodField()
    issued_by = serializers.SerializerMethodField()
    ended_by = serializers.SerializerMethodField()

    class Meta:
        model = UserBan
        fields = [
            "id", "user", "reason", "issued_by", "report", "created_at",
            "expires_at", "ended_at", "ended_by",
        ]

    def get_user(self, ban):
        return person(ban.user)

    def get_issued_by(self, ban):
        return person(ban.issued_by)

    def get_ended_by(self, ban):
        return person(ban.ended_by)


class AppealSerializer(serializers.ModelSerializer):
    ban = BanSerializer(read_only=True)
    decided_by = serializers.SerializerMethodField()

    class Meta:
        model = BanAppeal
        fields = [
            "id", "status", "message", "note", "created_at", "decided_at", "decided_by", "ban",
        ]

    def get_decided_by(self, appeal):
        return person(appeal.decided_by)


class WarningSerializer(serializers.ModelSerializer):
    issued_by = serializers.SerializerMethodField()

    class Meta:
        model = UserWarning
        fields = ["id", "reason", "issued_by", "report", "created_at"]

    def get_issued_by(self, warning):
        return person(warning.issued_by)


class EvidenceSerializer(serializers.ModelSerializer):
    sender = serializers.SerializerMethodField()

    class Meta:
        model = ReportEvidence
        fields = [
            "message_id", "sender", "message_type", "text", "attachment_name", "verified",
            "sent_at",
        ]

    def get_sender(self, item):
        return person(item.sender)


class EvidenceMessageSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    text = serializers.CharField(required=False, allow_blank=True, max_length=5000)


class EvidenceInputSerializer(serializers.Serializer):
    messages = EvidenceMessageSerializer(many=True, allow_empty=False, max_length=5)

    def validate_messages(self, rows):
        if len({row["id"] for row in rows}) != len(rows):
            raise serializers.ValidationError("The same message was sent twice.")
        return rows


def public_ban(ban):
    """What the banned person is told."""
    appeal = BanAppeal.objects.filter(ban=ban).first()
    return {
        "banned": True,
        "reason": ban.reason,
        "banned_at": ban.created_at,
        "expires_at": ban.expires_at,
        "permanent": ban.expires_at is None,
        "can_appeal": appeal is None,
        "appeal": appeal and {
            "status": appeal.status, "note": appeal.note, "created_at": appeal.created_at,
        },
    }


class TicketSerializer(serializers.ModelSerializer):
    """A ticket as its owner sees it."""

    class Meta:
        model = SupportTicket
        fields = [
            "ticket_id", "kind", "category", "subject", "message", "status",
            "created_at", "updated_at",
        ]


class AdminTicketSerializer(TicketSerializer):
    user = serializers.SerializerMethodField()

    class Meta(TicketSerializer.Meta):
        fields = ["user", *TicketSerializer.Meta.fields]

    def get_user(self, ticket):
        return person(ticket.user)


class TicketReplyInputSerializer(serializers.Serializer):
    message = serializers.CharField(max_length=2000)
    close = serializers.BooleanField(required=False, default=False)  # Staff only.


class TicketStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["open", "closed"])


def ticket_replies(ticket, *, for_staff):
    """The conversation. The user isn't told which staff member wrote."""
    return [
        {
            "from": "support" if reply.from_staff else "user",
            "message": reply.message,
            "created_at": reply.created_at,
            **({"author": person(reply.author)} if for_staff else {}),
        }
        for reply in ticket.replies.select_related("author")
    ]


# ---------- Reported groups and statuses ----------

class ContentReportInputSerializer(serializers.Serializer):
    reason = serializers.ChoiceField(choices=ContentReport.REASONS)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=2000, default="")


class GroupReportInputSerializer(ContentReportInputSerializer):
    # Messages from the group, as proof.
    messages = EvidenceMessageSerializer(many=True, required=False, max_length=5)

    def validate_messages(self, rows):
        if len({row["id"] for row in rows}) != len(rows):
            raise serializers.ValidationError("The same message was sent twice.")
        return rows


class ContentDecisionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=ContentReport.DECISIONS)
    # Shown to the owner.
    reason = serializers.CharField(required=False, allow_blank=True, max_length=255, default="")
    hours = serializers.IntegerField(  # Of the ban. Leave out for a permanent one.
        required=False, allow_null=True, min_value=1, max_value=24 * 365
    )

    def validate(self, data):
        if data["action"] != "dismiss" and not data["reason"]:
            raise serializers.ValidationError({"reason": "Tell the owner why."})
        return data


class ContentReportSerializer(serializers.ModelSerializer):
    reporter = serializers.SerializerMethodField()
    owner = serializers.SerializerMethodField()
    decided_by = serializers.SerializerMethodField()
    target_id = serializers.SerializerMethodField()
    title = serializers.SerializerMethodField()

    class Meta:
        model = ContentReport
        fields = [
            "id", "kind", "target_id", "title", "reason", "notes", "status", "reporter",
            "owner", "created_at", "decision", "decision_note", "decided_by", "decided_at",
        ]

    def get_reporter(self, report):
        return person(report.reporter)

    def get_owner(self, report):
        return person(report.owner)

    def get_decided_by(self, report):
        return person(report.decided_by)

    def get_target_id(self, report):
        return str(report.conversation_id) if report.kind == "group" else report.status_id

    def get_title(self, report):
        """A line for the list: the group's name, or the status's words."""
        shot = report.snapshot
        if report.kind == "group":
            return shot.get("name", "")
        return (shot.get("text_content") or shot.get("caption") or "")[:100]


class DisabledGroupSerializer(serializers.ModelSerializer):
    group_id = serializers.UUIDField(source="conversation_id")
    name = serializers.SerializerMethodField()
    disabled_by = serializers.SerializerMethodField()

    class Meta:
        model = DisabledGroup
        fields = ["group_id", "name", "reason", "disabled_by", "created_at"]

    def get_name(self, row):
        from chats.group_views import _get_group_meta

        return (_get_group_meta(row.conversation_id) or {}).get("name", "")

    def get_disabled_by(self, row):
        return person(row.disabled_by)


# ---------- Suspicious accounts ----------

class FlagDecisionSerializer(ContentDecisionSerializer):
    action = serializers.ChoiceField(choices=AccountFlag.DECISIONS)


class AccountFlagSerializer(serializers.ModelSerializer):
    user = serializers.SerializerMethodField()
    decided_by = serializers.SerializerMethodField()
    reasons = serializers.SerializerMethodField()

    class Meta:
        model = AccountFlag
        fields = [
            "id", "user", "reasons", "signals", "status", "created_at", "decision",
            "decision_note", "decided_by", "decided_at",
        ]

    def get_user(self, flag):
        return person(flag.user)

    def get_decided_by(self, flag):
        return person(flag.decided_by)

    def get_reasons(self, flag):
        """Which signals went over their limit."""
        from .services import SPAM_LIMITS

        return [
            name for name, (limit, _) in SPAM_LIMITS.items()
            if flag.signals.get(name, 0) >= limit
        ]


# ---------- App settings and announcements ----------

class AppSettingsSerializer(serializers.ModelSerializer):
    _version = {"regex": r"^\d{1,5}(\.\d{1,5}){0,3}$", "required": False, "allow_blank": True}

    min_android_version = serializers.RegexField(**_version)
    min_ios_version = serializers.RegexField(**_version)
    updated_by = serializers.SerializerMethodField()

    class Meta:
        model = AppSettings
        exclude = ["id"]

    def get_updated_by(self, row):
        return person(row.updated_by)

    def validate(self, data):
        def new(name):
            return data.get(name, getattr(self.instance, name))

        if new("force_update") and not (new("min_android_version") or new("min_ios_version")):
            raise serializers.ValidationError(
                {"force_update": "Set a minimum Android or iOS version first."}
            )
        return data


class AnnouncementSerializer(serializers.ModelSerializer):
    # Leave out to send it now.
    scheduled_for = serializers.DateTimeField(required=False)
    created_by = serializers.SerializerMethodField()

    class Meta:
        model = Announcement
        fields = [
            "id", "kind", "title", "body", "audience", "scheduled_for", "status", "sent_to",
            "finished_at", "created_by", "created_at",
        ]
        read_only_fields = ["status", "sent_to", "finished_at"]

    def get_created_by(self, row):
        return person(row.created_by)

    def validate_scheduled_for(self, when):
        if when < timezone.now():
            raise serializers.ValidationError("This time has passed.")
        return when


# ---------- GIFs and animated reactions for EXI Pop ----------

POP_MAX_BYTES = 5 * 1024 * 1024
POP_MAX_EDGE = 1024
POP_MAX_FRAMES = 300


def _read_animation(upload):
    """(file type, width, height) of a GIF or animated WebP, going by what is
    in it and not by its name. None when it is neither."""
    from PIL import Image

    try:
        with Image.open(upload, formats=("GIF", "WEBP")) as image:
            width, height = image.size
            # Before any frame is unpacked: a small file can hold a huge one.
            if max(width, height) > POP_MAX_EDGE:
                raise serializers.ValidationError(
                    f"Use at most {POP_MAX_EDGE} x {POP_MAX_EDGE} pixels."
                )
            frames = getattr(image, "n_frames", 1)
            if frames < 2:
                raise serializers.ValidationError("This picture is not animated.")
            if frames > POP_MAX_FRAMES:
                raise serializers.ValidationError(f"Use at most {POP_MAX_FRAMES} frames.")
            return image.format.lower(), width, height
    except serializers.ValidationError:
        raise
    except Exception:  # Pillow raises many kinds for a broken file.
        return None


def _read_lottie(upload):
    """The same for a Lottie animation."""
    upload.seek(0)
    try:
        data = json.loads(upload.read().decode("utf-8"))
        width, height = int(data["w"]), int(data["h"])
        layers, assets = data["layers"], data.get("assets") or []
        frames = float(data["op"]) - float(data["ip"])
        pictures = [a["p"] for a in assets if a.get("p") is not None]
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        return None
    if not isinstance(layers, list) or not layers or frames <= 0:
        return None
    if min(width, height) < 1 or max(width, height) > 4096:
        return None
    # Else every phone that plays it would fetch from someone else's server.
    if not all(isinstance(p, str) and p.startswith("data:") for p in pictures):
        raise serializers.ValidationError("Export the Lottie file with its pictures inside it.")
    return "lottie", width, height


class PopMediaSerializer(serializers.ModelSerializer):
    """One as the app gets it."""
    url = serializers.SerializerMethodField()

    class Meta:
        model = PopMedia
        fields = [
            "id", "kind", "name", "category", "tags", "file_type", "url", "width",
            "height", "size_bytes",
        ]
        read_only_fields = ["file_type", "width", "height", "size_bytes"]

    def get_url(self, item):
        return file_field_url(item.file, self.context.get("request"))


class AdminPopMediaSerializer(PopMediaSerializer):
    created_by = serializers.SerializerMethodField()
    file = serializers.FileField(write_only=True)

    class Meta(PopMediaSerializer.Meta):
        fields = [
            *PopMediaSerializer.Meta.fields, "file", "is_active", "position",
            "created_by", "created_at",
        ]

    def get_created_by(self, item):
        return person(item.created_by)

    def validate_file(self, upload):
        if self.instance is not None:
            raise serializers.ValidationError("The file can't be changed. Upload a new one.")
        if upload.size > POP_MAX_BYTES:
            raise serializers.ValidationError(
                f"Use a file of at most {POP_MAX_BYTES // 1024 // 1024} MB."
            )
        found = _read_animation(upload) or _read_lottie(upload)
        if found is None:
            raise serializers.ValidationError(
                "Upload a GIF, an animated WebP or a Lottie JSON file."
            )
        upload.seek(0)
        self._found = found
        upload.name = f"{uuid.uuid4().hex}.{'json' if found[0] == 'lottie' else found[0]}"
        return upload

    def create(self, data):
        file_type, width, height = self._found
        # Form data without the field reads as "off"; a new one starts on.
        if "is_active" not in self.initial_data:
            data["is_active"] = True
        return super().create({
            **data, "file_type": file_type, "width": width, "height": height,
            "size_bytes": data["file"].size,
        })
