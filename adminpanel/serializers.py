from rest_framework import serializers

from .models import BanAppeal, ReportEvidence, UserBan, UserWarning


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
