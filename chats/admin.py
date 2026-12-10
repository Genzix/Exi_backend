from django.contrib import admin

from .models import (
    AttachmentDownload,
    Call,
    CallParticipant,
    CallRecording,
    Conversation,
    ConversationParticipant,
    Media,
    Message,
    Notification,
    Report,
)


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'recipient',
        'notification_type',
        'title',
        'is_read',
        'created_at',
    )
    list_filter = ('notification_type', 'is_read', 'created_at')
    search_fields = ('title', 'body', 'recipient__username', 'recipient__exi_id')
    raw_id_fields = ('recipient', 'sender', 'conversation', 'message')


@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'reporter',
        'reported_user',
        'reason',
        'status',
        'created_at',
    )
    list_filter = ('status', 'reason', 'created_at')
    search_fields = (
        'notes',
        'reporter__exi_id',
        'reporter__email',
        'reported_user__exi_id',
        'reported_user__email',
    )
    raw_id_fields = ('reporter', 'reported_user', 'conversation')
    readonly_fields = ('created_at',)


class CallParticipantInline(admin.TabularInline):
    model = CallParticipant
    extra = 0
    raw_id_fields = ('user', 'invited_by')
    readonly_fields = ('invited_at', 'joined_at', 'last_joined_at', 'left_at',
                       'last_seen_at', 'seconds_in_call', 'livekit_sid', 'hand_raised_at')


class CallRecordingInline(admin.TabularInline):
    model = CallRecording
    extra = 0
    raw_id_fields = ('started_by', 'stopped_by', 'message')
    readonly_fields = ('state', 'room_name', 'egress_id', 'audio_only', 'file_name', 'file_size',
                       'duration_seconds', 'error', 'started_at', 'stopped_at', 'finished_at')


@admin.register(Call)
class CallAdmin(admin.ModelAdmin):
    list_display = ('id', 'call_type', 'is_group', 'status', 'caller', 'callee', 'started_at', 'duration_seconds')
    list_filter = ('call_type', 'is_group', 'status')
    raw_id_fields = ('conversation', 'caller', 'callee')
    inlines = [CallParticipantInline, CallRecordingInline]


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ('id', 'sender', 'message_type', 'status', 'is_encrypted', 'created_at')
    list_filter = ('message_type', 'status', 'is_encrypted')
    search_fields = ('content', 'sender__exi_id')
    raw_id_fields = ('conversation', 'sender', 'media')


admin.site.register(Conversation)
admin.site.register(ConversationParticipant)
admin.site.register(Media)


@admin.register(AttachmentDownload)
class AttachmentDownloadAdmin(admin.ModelAdmin):
    list_display = ('message', 'user', 'downloaded_at')
    search_fields = ('message__id', 'user__username')
    raw_id_fields = ('message', 'user')
