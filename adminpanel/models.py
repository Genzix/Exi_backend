"""Moderation records: bans, appeals against them, warnings, and the messages
sent along with a report. Roles and the admin login: accounts/admin_roles.py
and accounts/admin_auth.py.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class UserBan(models.Model):
    """One ban, kept after it ends. The account itself is closed through
    ``User.is_active``; see services.py."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bans"
    )
    reason = models.CharField(max_length=255)  # Shown to the user.
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    report = models.ForeignKey(
        "chats.Report", on_delete=models.SET_NULL, null=True, blank=True, related_name="bans"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)  # Null: permanent.
    ended_at = models.DateTimeField(null=True, blank=True)
    # Who lifted it. Null on an ended ban: it ran out.
    ended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    # False when the person had already deactivated the account themselves:
    # the end of the ban must not open it again.
    reopens_account = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user"], condition=Q(ended_at__isnull=True), name="one_open_ban_per_user"
            ),
        ]
        indexes = [models.Index(fields=["ended_at", "expires_at"], name="ban_ended_expires_idx")]

    def __str__(self):
        return f"Ban {self.pk} of user {self.user_id}"

    @property
    def has_run_out(self):
        return self.expires_at is not None and self.expires_at <= timezone.now()


class BanAppeal(models.Model):
    """ "Request a review": one per ban."""

    STATUSES = (("pending", "Pending"), ("accepted", "Accepted"), ("rejected", "Rejected"))

    ban = models.OneToOneField(UserBan, on_delete=models.CASCADE, related_name="appeal")
    message = models.TextField()
    status = models.CharField(max_length=10, choices=STATUSES, default="pending", db_index=True)
    note = models.CharField(max_length=255, blank=True)  # The answer, shown to the user.
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]  # Longest waiting first.

    def __str__(self):
        return f"Appeal {self.pk} ({self.status})"


class UserWarning(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="warnings_received"
    )
    reason = models.CharField(max_length=255)
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    report = models.ForeignKey(
        "chats.Report", on_delete=models.SET_NULL, null=True, blank=True, related_name="warnings"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"Warning {self.pk} to user {self.user_id}"


class ReportEvidence(models.Model):
    """A copy of one message the reporter chose to send with their report. A
    copy, so it survives the message being deleted or disappearing."""

    report = models.ForeignKey("chats.Report", on_delete=models.CASCADE, related_name="evidence")
    message_id = models.UUIDField()
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    message_type = models.CharField(max_length=10)
    text = models.TextField(blank=True)
    attachment_name = models.CharField(max_length=255, blank=True)
    # True: the server's own copy of the text. False: an encrypted message,
    # whose text is what the reporter's phone says it was.
    verified = models.BooleanField(default=True)
    sent_at = models.DateTimeField()

    class Meta:
        ordering = ["sent_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["report", "message_id"], name="uniq_report_evidence"),
        ]

    def __str__(self):
        return f"Evidence {self.pk} for report {self.report_id}"
