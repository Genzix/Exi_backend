"""HTTP layer of the AI Assist Hub, under /api/assist/. See README.md."""
from datetime import datetime, timedelta, timezone as dt_timezone
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from . import hub, relationships, services
from .models import AssistChatOff, AssistItem, SelectedContact, SignalPreference
from .serializers import (
    ActionSerializer, ContactSerializer, ControlsSerializer, ItemCreateSerializer,
    ItemEditSerializer, known_contact, my_chat,
)

PAGE = 200
MAX_CONTACTS = 50


def _not_found(what='Item'):
    return Response({'detail': f'{what} not found.'}, status=status.HTTP_404_NOT_FOUND)


def _card(user, item):
    return hub.card(item, hub.labels_for(user))


class AssistView(APIView):
    """Turns the services' refusals into answers."""

    def handle_exception(self, exc):
        if isinstance(exc, services.NotAllowed):
            return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
        if isinstance(exc, services.Conflict):
            return Response(
                {'detail': exc.detail, 'item': _card(self.request.user, exc.item)},
                status=status.HTTP_409_CONFLICT,
            )
        return super().handle_exception(exc)


class HubView(AssistView):
    """GET hub/: the whole EXI page."""

    def get(self, request):
        relationships.refresh_user(request.user)
        return Response(hub.build(request.user))


class DigestView(AssistView):
    """GET digest/: the morning summary."""

    def get(self, request):
        relationships.refresh_user(request.user)
        return Response(hub.digest(request.user))


def _read_cursor(raw):
    try:
        stamp, _, last = raw.partition('_')
        return datetime.fromtimestamp(int(stamp) / 1e6, dt_timezone.utc), UUID(last)
    except (ValueError, OverflowError, OSError):
        return None


def _cursor(at, item_id):
    epoch = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)
    return f'{(at - epoch) // timedelta(microseconds=1)}_{item_id}'


class ItemsView(AssistView):
    """
    GET  items/?cursor=: what changed since, for keeping phones in step.
    POST items/: one encrypted record, or {"items": [...]} (up to 50).
    """

    def get(self, request):
        started = timezone.now()
        items = AssistItem.objects.filter(user=request.user).select_related('contact')
        raw, reset = request.query_params.get('cursor'), False
        if raw:
            cursor = _read_cursor(raw)
            # Tombstones are gone after a while: an older phone starts over.
            if cursor is None or cursor[0] < started - services.KEEP_CLOSED:
                reset = True
            else:
                at, last = cursor
                items = items.filter(Q(updated_at__gt=at) | Q(updated_at=at, id__gt=last))
        if not raw or reset:
            items = items.exclude(state='deleted')
        rows = list(items.order_by('updated_at', 'id')[:PAGE + 1])
        more, rows = len(rows) > PAGE, rows[:PAGE]
        if more:
            cursor = _cursor(rows[-1].updated_at, rows[-1].id)
        else:
            # A little overlap: a write still committing is not skipped.
            # Getting an item twice is harmless (compare `version`).
            cursor = _cursor(started - timedelta(seconds=5), UUID(int=0))
        labels = hub.labels_for(request.user)
        return Response({
            'items': [hub.card(i, labels) for i in rows],
            'cursor': cursor, 'has_more': more, 'reset': reset,
        })

    def post(self, request):
        many = isinstance(request.data, dict) and 'items' in request.data
        raw = request.data['items'] if many else [request.data]
        if not isinstance(raw, list) or not 1 <= len(raw) <= 50:
            return Response(
                {'detail': 'Send 1 to 50 items.'}, status=status.HTTP_400_BAD_REQUEST
            )
        results = []
        for entry in raw:
            data = ItemCreateSerializer(data=entry, context={'request': request})
            if not many:
                data.is_valid(raise_exception=True)
            elif not data.is_valid():
                # One bad record must not hold up the rest of an offline queue.
                results.append({'decision': 'invalid', 'errors': data.errors, 'item': None})
                continue
            try:
                item, decision = services.save_detection(request.user, data.validated_data)
            except services.NotAllowed as exc:
                if not many:
                    raise
                results.append({'decision': 'not_allowed', 'detail': str(exc), 'item': None})
                continue
            results.append({
                'decision': decision, 'item': _card(request.user, item) if item else None,
            })
        if many:
            return Response({'results': results})
        created = results[0]['decision'] in ('active', 'suggested')
        return Response(
            results[0], status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )


class ItemView(AssistView):
    """GET / PATCH / DELETE items/<id>/. PATCH takes an optional `version`."""

    def _get(self, request, item_id):
        return AssistItem.objects.filter(user=request.user, id=item_id).exclude(
            state='deleted'
        ).select_related('contact').first()

    def get(self, request, item_id):
        item = self._get(request, item_id)
        return Response(_card(request.user, item)) if item else _not_found()

    def patch(self, request, item_id):
        item = self._get(request, item_id)
        if item is None:
            return _not_found()
        data = ItemEditSerializer(item, data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        version = request.data.get('version')
        if version is not None and not isinstance(version, int):
            return Response(
                {'version': ['A whole number.']}, status=status.HTTP_400_BAD_REQUEST
            )
        item = services.edit(request.user, item_id, data.validated_data, version)
        return Response(_card(request.user, item)) if item else _not_found()

    def delete(self, request, item_id):
        if not services.delete(request.user, item_id):
            return _not_found()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ItemActionView(AssistView):
    """POST items/<id>/action/ {"action": "snooze", "minutes": 60, "version": 3}"""

    def post(self, request, item_id):
        data = ActionSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        params = dict(data.validated_data)
        item = services.act(
            request.user, item_id, params.pop('action'), params, params.pop('version', None)
        )
        return Response(_card(request.user, item)) if item else _not_found()


class ControlsView(AssistView):
    """GET / PATCH controls/: EXI Controls."""

    def _answer(self, user, **more):
        return Response({
            **ControlsSerializer(services.settings_for(user)).data,
            'chats_off': [
                str(c) for c in AssistChatOff.objects.filter(user=user)
                .values_list('conversation_id', flat=True)
            ],
            **more,
        })

    def get(self, request):
        return self._answer(request.user)

    def patch(self, request):
        user = request.user
        with transaction.atomic():
            services.lock_user(user)
            settings = services.settings_for(user)
            data = ControlsSerializer(settings, data=request.data, partial=True)
            data.is_valid(raise_exception=True)
            sync = data.validated_data.pop('sync_enabled', settings.sync_enabled)
            removed = services.set_sync(user, sync) if sync != settings.sync_enabled else 0
            settings.sync_enabled = sync
            data.save()
            if {'timezone', 'quiet_from', 'quiet_to'} & set(data.validated_data):
                services.reschedule_all(user)
        return self._answer(user, records_removed=removed)


class ChatControlView(AssistView):
    """PUT controls/chats/<chat_id>/ {"enabled": false}"""

    def put(self, request, chat_id):
        enabled = request.data.get('enabled')
        if not isinstance(enabled, bool):
            return Response(
                {'enabled': ['Send true or false.']}, status=status.HTTP_400_BAD_REQUEST
            )
        chat = my_chat(request.user, chat_id)
        if chat is None:
            return _not_found('Chat')
        removed = services.set_chat(request.user, chat, enabled)
        return Response({
            'conversation_id': str(chat.id), 'enabled': enabled, 'records_removed': removed,
        })


class MutedView(AssistView):
    """GET controls/muted/, DELETE controls/muted/<id>/: undo "Never suggest
    this" and "Disable similar alerts"."""

    def get(self, request):
        muted = SignalPreference.objects.filter(user=request.user, muted=True).order_by('-updated_at')
        return Response({'muted': [
            {'id': p.id, 'scope': p.scope, 'value': p.value, 'since': p.updated_at} for p in muted
        ]})

    def delete(self, request, pref_id):
        # The count goes with it, or the next dismissal would mute it again.
        gone, _ = SignalPreference.objects.filter(
            user=request.user, id=pref_id, muted=True
        ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT) if gone else _not_found()


class ContactsView(AssistView):
    """GET / POST contacts/: who Stay Connected is about."""

    def get(self, request):
        rows = SelectedContact.objects.filter(user=request.user).select_related('contact')
        return Response({'contacts': ContactSerializer(rows, many=True).data})

    def post(self, request):
        contact_id = request.data.get('contact_id')
        contact = known_contact(request.user, contact_id) if type(contact_id) is int else None
        if contact is None:
            return Response(
                {'contact_id': ['Contact not found.']}, status=status.HTTP_400_BAD_REQUEST
            )
        with transaction.atomic():
            services.lock_user(request.user)
            mine = SelectedContact.objects.filter(user=request.user)
            existing = mine.filter(contact=contact).first()
            if existing is None and mine.count() >= MAX_CONTACTS:
                return Response(
                    {'detail': f'You can choose up to {MAX_CONTACTS} people.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            data = ContactSerializer(existing, data=request.data, partial=existing is not None)
            data.is_valid(raise_exception=True)
            sc = data.save(user=request.user, contact=contact)
        relationships.refresh(sc)
        return Response(
            ContactSerializer(sc).data,
            status=status.HTTP_200_OK if existing else status.HTTP_201_CREATED,
        )


class ContactView(AssistView):
    """PATCH / DELETE contacts/<id>/"""

    def _get(self, request, pk):
        return SelectedContact.objects.select_related('user', 'contact').filter(
            user=request.user, pk=pk
        ).first()

    def patch(self, request, pk):
        sc = self._get(request, pk)
        if sc is None:
            return _not_found('Contact')
        data = ContactSerializer(sc, data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        sc = data.save()
        relationships.refresh(sc)
        return Response(ContactSerializer(sc).data)

    def delete(self, request, pk):
        sc = self._get(request, pk)
        if sc is None:
            return _not_found('Contact')
        relationships.forget(sc)
        return Response(status=status.HTTP_204_NO_CONTENT)


class KnownDataView(AssistView):
    """GET data/: what EXI knows about you. DELETE data/: forget all of it."""

    def get(self, request):
        user = request.user
        items = AssistItem.objects.filter(user=user).exclude(state='deleted').select_related('contact')
        contacts = SelectedContact.objects.filter(user=user).select_related('contact')
        labels = hub.labels_for(user)
        return Response({
            'controls': ControlsSerializer(services.settings_for(user)).data,
            'items': [hub.card(i, labels) for i in items.order_by('created_at')],
            'contacts': ContactSerializer(contacts, many=True).data,
            'learned': [
                {'scope': p.scope, 'value': p.value, 'acted': p.acted,
                 'dismissed': p.dismissed, 'muted': p.muted}
                for p in SignalPreference.objects.filter(user=user).order_by('id')
            ],
        })

    def delete(self, request):
        services.forget_everything(request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)
