"""Online status reaches the people you chat with as it changes."""
import asyncio
import json
from datetime import timedelta
from unittest import mock

from asgiref.sync import async_to_sync, sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from accounts import sessions
from accounts.models import BlockedUser, User, UserDevice
from accounts.presence import PRESENCE_FRESH, is_online_now
from accounts.test_device_sessions import _Phones
from accounts.user_preferences import update_section_preferences
from chats.models import Conversation, ConversationParticipant


@override_settings(
    SECURE_SSL_REDIRECT=False,
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class PresencePushTests(_Phones, TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.user = self.make_user("me")
        self.friend = self.make_user("friend")
        self.chat = Conversation.objects.create(type="direct")
        for user in (self.user, self.friend):
            ConversationParticipant.objects.create(conversation=self.chat, user=user)
        self.mine = self.login("mine")
        self.theirs = self.login("theirs", self.friend)

    async def open(self, client, path="/ws/calls/"):
        from exi_chat_backend.asgi import application

        socket = WebsocketCommunicator(
            application,
            f"{path}?token={client.tokens['access']}",
            headers=[(b"origin", b"http://localhost"), (b"host", b"localhost")],
        )
        self.assertTrue((await socket.connect())[0])
        return socket

    async def say(self, client, online):
        answer = await sync_to_async(client.post)(
            "/api/profile/status/", {"is_online": online}, format="json"
        )
        self.assertEqual(answer.status_code, 200)

    async def frame(self, socket):
        return json.loads(await socket.receive_from(timeout=3))

    def test_coming_and_going_is_pushed_once_each(self):
        async def run():
            socket = await self.open(self.theirs)
            await self.say(self.mine, True)
            frame = await self.frame(socket)
            self.assertEqual(
                (frame["type"], frame["chat_id"], frame["user_id"], frame["is_online"]),
                ("presence_update", str(self.chat.id), self.user.id, True),
            )
            await self.say(self.mine, True)
            self.assertTrue(await socket.receive_nothing())
            await self.say(self.mine, False)
            frame = await self.frame(socket)
            self.assertEqual((frame["is_online"], frame["status"]), (False, "offline"))
            self.assertIsNotNone(frame["last_seen"])
            await socket.disconnect()

        async_to_sync(run)()

    def test_privacy_and_blocks_hold(self):
        async def run():
            socket = await self.open(self.theirs)
            await sync_to_async(update_section_preferences)(
                self.user.id, "privacy", {"online_status": "nobody", "last_seen": "nobody"}
            )
            await self.say(self.mine, True)
            self.assertTrue(await socket.receive_nothing())
            await sync_to_async(update_section_preferences)(
                self.user.id, "privacy", {"online_status": "everyone", "last_seen": "everyone"}
            )
            await sync_to_async(BlockedUser.objects.create)(
                blocker=self.user, blocked=self.friend
            )
            await self.say(self.mine, False)
            self.assertTrue(await socket.receive_nothing())
            await socket.disconnect()

        async_to_sync(run)()

    def test_opening_a_chat_tells_their_presence_and_leaving_is_not_offline(self):
        async def run():
            await self.say(self.mine, True)
            inbox = await self.open(self.theirs)
            room = await self.open(self.theirs, f"/ws/chat/{self.chat.id}/")
            frame = await self.frame(room)
            self.assertEqual(
                (frame["type"], frame["user_id"], frame["is_online"]),
                ("presence_update", self.user.id, True),
            )
            my_room = await self.open(self.mine, f"/ws/chat/{self.chat.id}/")
            await my_room.disconnect()
            self.assertTrue(await inbox.receive_nothing())
            await room.disconnect()
            await inbox.disconnect()

        async_to_sync(run)()

    def test_a_killed_app_goes_offline_and_returns_with_its_socket(self):
        async def run():
            socket = await self.open(self.theirs)
            phone = await self.open(self.mine)
            await self.say(self.mine, True)
            self.assertTrue((await self.frame(socket))["is_online"])
            await phone.disconnect()
            self.assertFalse((await self.frame(socket))["is_online"])
            phone = await self.open(self.mine)
            self.assertTrue((await self.frame(socket))["is_online"])
            await phone.disconnect()
            await asyncio.sleep(0.2)
            await socket.disconnect()

        with mock.patch.object(sessions, "DROP_GRACE_SECONDS", 0.05):
            async_to_sync(run)()

    def test_a_quick_reconnect_is_not_noticed(self):
        async def run():
            socket = await self.open(self.theirs)
            phone = await self.open(self.mine)
            await self.say(self.mine, True)
            await self.frame(socket)
            await phone.disconnect()
            phone = await self.open(self.mine)
            await asyncio.sleep(0.4)
            self.assertTrue(await socket.receive_nothing())
            await phone.disconnect()
            await asyncio.sleep(0.4)
            await socket.disconnect()

        with mock.patch.object(sessions, "DROP_GRACE_SECONDS", 0.2):
            async_to_sync(run)()

    def test_a_long_visit_stays_online(self):
        self.mine.post("/api/profile/status/", {"is_online": True}, format="json")
        old = timezone.now() - PRESENCE_FRESH - timedelta(seconds=1)
        User.objects.filter(pk=self.user.pk).update(last_seen=old)
        UserDevice.objects.filter(user=self.user).update(online_at=old)
        device = UserDevice.objects.get(user=self.user)
        sessions.keep_device_online(self.user.id, device.session_id)
        self.user.refresh_from_db()
        self.assertTrue(is_online_now(self.user))
