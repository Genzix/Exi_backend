from django.contrib import admin

from .models import ExternalCall, ExternalUser, IntegrationClient, IntegrationEvent


@admin.register(IntegrationClient)
class IntegrationClientAdmin(admin.ModelAdmin):
    list_display = ('name', 'key_lookup', 'webhook_url', 'is_active', 'created_at')
    readonly_fields = ('key_lookup', 'created_at')
    # New keys: `manage.py create_integration_client` (the key is shown once).


@admin.register(ExternalUser)
class ExternalUserAdmin(admin.ModelAdmin):
    list_display = ('external_id', 'client', 'user', 'created_at')
    list_filter = ('client',)
    search_fields = ('external_id',)
    raw_id_fields = ('user',)


@admin.register(ExternalCall)
class ExternalCallAdmin(admin.ModelAdmin):
    list_display = ('external_ref', 'client', 'call', 'auto_record', 'auto_transcribe', 'created_at')
    list_filter = ('client',)
    search_fields = ('external_ref',)
    raw_id_fields = ('call', 'host', 'guest')


@admin.register(IntegrationEvent)
class IntegrationEventAdmin(admin.ModelAdmin):
    list_display = ('type', 'client', 'created_at', 'attempts', 'delivered_at', 'last_error')
    list_filter = ('client', 'type')
    readonly_fields = ('payload',)
