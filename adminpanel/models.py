"""Moderation records: bans, appeals against them, warnings, and the messages
sent along with a report. Support tickets, and reported groups and statuses. Roles and the admin login: accounts/admin_roles.py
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


class SupportTicket(models.Model):
    """What someone sent through Contact support or Report a problem.

    open ──staff reply──> answered ──they write back──> open
      └──────────────close────> closed ──they write back──┘
    """

    KINDS = (("support", "Contact support"), ("problem", "Problem report"))
    STATUSES = (
        ("open", "Open"),  # Waiting for staff.
        ("answered", "Answered"),  # Waiting for the user.
        ("closed", "Closed"),
    )

    ticket_id = models.CharField(max_length=16, unique=True)  # EXI-1A2B3C4D
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="support_tickets"
    )
    kind = models.CharField(max_length=10, choices=KINDS)
    category = models.CharField(max_length=50, blank=True)
    subject = models.CharField(max_length=200, blank=True)
    message = models.TextField()
    status = models.CharField(max_length=10, choices=STATUSES, default="open")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)  # Last reply or status change.

    class Meta:
        ordering = ["updated_at", "id"]  # Longest waiting first.
        indexes = [models.Index(fields=["status", "updated_at"], name="ticket_status_updated_idx")]

    def __str__(self):
        return f"{self.ticket_id} ({self.status})"


class TicketReply(models.Model):
    ticket = models.ForeignKey(SupportTicket, on_delete=models.CASCADE, related_name="replies")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    from_staff = models.BooleanField()
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"Reply {self.pk} on ticket {self.ticket_id}"


class ContentReport(models.Model):
    """Someone reported a group or a status. (Reports about a person are
    chats.Report.)"""

    KINDS = (("group", "Group"), ("status", "Status"))
    REASONS = (
        ("spam", "Spam"),
        ("harassment", "Harassment"),
        ("impersonation", "Impersonation"),
        ("fraud", "Fraud"),
        ("inappropriate", "Inappropriate content"),
        ("threats", "Threats"),
        ("other", "Other"),
    )
    STATUSES = (("pending", "Pending"), ("resolved", "Resolved"))
    DECISIONS = (
        ("dismiss", "Nothing wrong"),
        ("warn", "Warned the owner"),
        ("remove", "Taken down, owner warned"),
        ("ban", "Taken down, owner banned"),
    )

    kind = models.CharField(max_length=10, choices=KINDS)
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    # Who posted the status, or owned the group when it was reported.
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="content_reports",
    )
    # One of the two, by kind. Statuses aren't in a table.
    conversation = models.ForeignKey(
        "chats.Conversation", on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    status_id = models.CharField(max_length=64, blank=True)
    reason = models.CharField(max_length=20, choices=REASONS)
    notes = models.TextField(blank=True)
    # What it looked like when reported: a status is gone after 24 hours, and
    # a group can be renamed.
    snapshot = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=STATUSES, default="pending")
    decision = models.CharField(max_length=10, choices=DECISIONS, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]  # Longest waiting first.
        constraints = [
            models.UniqueConstraint(
                fields=["reporter", "conversation"],
                condition=Q(status="pending", kind="group"),
                name="one_pending_group_report",
            ),
            models.UniqueConstraint(
                fields=["reporter", "status_id"],
                condition=Q(status="pending", kind="status"),
                name="one_pending_status_report",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "created_at"], name="content_report_queue_idx"),
            models.Index(fields=["status_id"], name="content_report_status_idx"),
        ]

    def __str__(self):
        return f"{self.kind} report {self.pk} ({self.status})"

    def same_target(self):
        """Every report about this group or status, this one included."""
        return ContentReport.objects.filter(
            kind=self.kind, conversation_id=self.conversation_id, status_id=self.status_id
        )


class DisabledGroup(models.Model):
    """A group taken down by staff, kept after it is restored. Its members
    stay in it and can read it; chats.utils.group_is_disabled stops the rest."""

    conversation = models.ForeignKey(
        "chats.Conversation", on_delete=models.CASCADE, related_name="takedowns"
    )
    reason = models.CharField(max_length=255)
    disabled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    ended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["conversation"], condition=Q(ended_at__isnull=True),
                name="one_open_takedown_per_group",
            ),
        ]

    def __str__(self):
        return f"Takedown {self.pk} of group {self.conversation_id}"


class AccountFlag(models.Model):
    """An account the spam scan found suspicious (services.py), for a
    moderator to check. The scan itself never warns or bans."""

    STATUSES = (("pending", "Pending"), ("resolved", "Resolved"))
    DECISIONS = (("dismiss", "Nothing wrong"), ("warn", "Warned"), ("ban", "Banned"))

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="spam_flags"
    )
    # The most seen of each since it was flagged:
    # {"new_chats": 41, "reporters": 1, "blockers": 6}
    signals = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=STATUSES, default="pending")
    decision = models.CharField(max_length=10, choices=DECISIONS, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]  # Longest waiting first.
        constraints = [
            models.UniqueConstraint(
                fields=["user"], condition=Q(status="pending"), name="one_pending_flag_per_user"
            ),
        ]
        indexes = [models.Index(fields=["status", "created_at"], name="account_flag_queue_idx")]

    def __str__(self):
        return f"Flag {self.pk} on user {self.user_id} ({self.status})"


class AppSettings(models.Model):
    """The app's switches: one row, made the first time it is saved. Read it
    with services.app_settings()."""

    maintenance_mode = models.BooleanField(default=False)
    maintenance_message = models.CharField(
        max_length=255, default="EXI is being updated. Please try again soon."
    )
    # Older versions are asked to update; with force_update they have to.
    min_android_version = models.CharField(max_length=20, blank=True)
    min_ios_version = models.CharField(max_length=20, blank=True)
    force_update = models.BooleanField(default=False)
    registrations_enabled = models.BooleanField(default=True)
    business_registration_enabled = models.BooleanField(default=True)
    voice_calls_enabled = models.BooleanField(default=True)
    video_calls_enabled = models.BooleanField(default=True)
    assistant_enabled = models.BooleanField(default=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "app settings"

    def __str__(self):
        return "App settings"


class Announcement(models.Model):
    """A notification from EXI to everyone, or to one kind of user. Sent by
    the send_announcements command."""

    KINDS = (
        ("general", "General"),
        ("maintenance", "Maintenance"),
        ("update", "App update"),
        ("security", "Security"),
    )
    AUDIENCES = (
        ("all", "Everyone"),
        ("android", "Android users"),
        ("ios", "iPhone users"),
        ("business", "Businesses"),
    )
    STATUSES = (
        ("scheduled", "Scheduled"),
        ("sending", "Sending"),
        ("sent", "Sent"),
        ("cancelled", "Cancelled"),
    )

    kind = models.CharField(max_length=15, choices=KINDS, default="general")
    title = models.CharField(max_length=120)
    body = models.CharField(max_length=255)
    audience = models.CharField(max_length=10, choices=AUDIENCES, default="all")
    status = models.CharField(max_length=10, choices=STATUSES, default="scheduled")
    scheduled_for = models.DateTimeField()
    # Sent in order of user id; everyone up to this one has been dealt with.
    last_user_id = models.BigIntegerField(default=0)
    sent_to = models.PositiveIntegerField(default=0)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["status", "scheduled_for"], name="announcement_due_idx")]

    def __str__(self):
        return f"{self.title} ({self.status})"


class PopMedia(models.Model):
    """A GIF or animated reaction that people can send as an EXI Pop. A sent
    message keeps only its id, so hiding one leaves old messages as they are."""

    KINDS = (("gif", "GIF"), ("reaction", "Animated reaction"))
    CATEGORIES = (("love", "Love"), ("fun", "Fun"), ("reactions", "Reactions"))
    FILE_TYPES = (("gif", "GIF"), ("webp", "Animated WebP"), ("lottie", "Lottie JSON"))

    kind = models.CharField(max_length=10, choices=KINDS)
    name = models.CharField(max_length=50)
    category = models.CharField(max_length=10, choices=CATEGORIES, default="fun")
    tags = models.CharField(max_length=200, blank=True)  # Words to find it by.
    file = models.FileField(upload_to="exi_pops/")
    file_type = models.CharField(max_length=10, choices=FILE_TYPES)
    size_bytes = models.PositiveIntegerField()
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    is_active = models.BooleanField(default=True)  # Off: can't be sent any more.
    position = models.PositiveIntegerField(default=0)  # Lowest first.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "-id"]
        verbose_name_plural = "pop media"

    def __str__(self):
        return f"{self.name} ({self.kind})"
