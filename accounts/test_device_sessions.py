"""One account on many devices: each login is its own session."""
from datetime import timedelta
from unittest import mock

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from accounts.models import UserDevice
from accounts.serializers import get_tokens
from accounts.sessions import ONLINE_WINDOW, keep_device_online
from accounts.utils import open_device_session
from chats.models import Conversation, ConversationParticipant, Message

User = get_user_model()
REFRESH = "/api/auth/token/refresh/"


class _Phones:
    def make_user(self, name="many"):
        return User.objects.create_user(
            username=name, email=f"{name}@example.com", password="Password123!",
            display_name=name,
        )

    def login(self, device_id, user=None):
        """Logs in on [device_id]: a client with its tokens."""
        user = user or self.user
        device = open_device_session(
            user,
            RequestFactory().post("/"),
            {"device_id": device_id, "platform": "android", "push_token": f"push-{device_id}"},
        )
        return self.client_for(get_tokens(user, device))

    def client_for(self, tokens):
        client = APIClient()
        client.tokens = tokens
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        return client

    def works(self, client):
        return client.get("/api/account/devices/").status_code == 200

    def refresh(self, tokens, **extra):
        return APIClient().post(REFRESH, {"refresh": tokens["refresh"], **extra})


class DeviceSessionTests(_Phones, APITestCase):
    def setUp(self):
        self.user = self.make_user()

    def device(self, device_id):
        return UserDevice.objects.get(user=self.user, device_id=device_id)

    def test_a_second_login_leaves_the_first_alone(self):
        a, b = self.login("a"), self.login("b")
        for client in (a, b):
            self.assertTrue(self.works(client))
            self.assertEqual(self.refresh(client.tokens).status_code, 200)
        # Both phones still ring.
        self.assertEqual(self.device("a").push_token, "push-a")
        self.assertEqual(self.device("b").push_token, "push-b")

    def test_logout_ends_only_this_device(self):
        a, b = self.login("a"), self.login("b")
        self.assertEqual(a.post("/api/auth/logout/", {}).status_code, 200)
        self.assertFalse(self.works(a))
        refused = self.refresh(a.tokens)
        self.assertEqual(refused.status_code, 401)
        self.assertIn("revoked", str(refused.data["detail"]).lower())
        self.assertEqual(self.device("a").push_token, "")
        self.assertTrue(self.works(b))
        self.assertEqual(self.device("b").push_token, "push-b")
        # And it can log in again.
        self.assertTrue(self.works(self.login("a")))

    def test_rotated_refresh_tokens_end_with_the_session(self):
        a = self.login("a")
        renewed = self.refresh(a.tokens)
        self.assertNotEqual(renewed.data["refresh"], a.tokens["refresh"])
        a.post("/api/auth/logout/", {})
        self.assertEqual(self.refresh(renewed.data).status_code, 401)

    def test_removing_a_lost_phone_logs_it_out(self):
        a, b = self.login("a"), self.login("b")
        self.assertEqual(b.delete("/api/account/devices/a/").status_code, 204)
        self.assertFalse(self.works(a))
        self.assertTrue(self.works(b))

    def test_logout_others_keeps_this_device(self):
        a, b = self.login("a"), self.login("b")
        answer = b.post("/api/account/devices/logout-others/", {})
        self.assertEqual(answer.status_code, 200)
        self.assertFalse(self.works(a))
        self.assertTrue(self.works(self.client_for(answer.data)))
        self.assertEqual(self.device("b").push_token, "push-b")

    def test_logout_everywhere(self):
        a, b = self.login("a"), self.login("b")
        a.post("/api/auth/logout/", {"all_devices": True}, format="json")
        self.assertFalse(self.works(a))
        self.assertFalse(self.works(b))

    def test_a_token_from_before_sessions_works_and_gets_tied(self):
        old = get_tokens(self.user)
        self.assertTrue(self.works(self.client_for(old)))
        self.assertEqual(self.refresh(old).status_code, 200)
        renewed = self.refresh(old, device_id="old-phone", platform="ios")
        self.assertEqual(renewed.status_code, 200)
        client = self.client_for(renewed.data)
        self.assertTrue(self.works(client))
        self.login("b").delete("/api/account/devices/old-phone/")
        self.assertFalse(self.works(client))
        # The old token can't bring the removed phone back.
        self.assertEqual(self.refresh(old, device_id="old-phone").status_code, 401)
        self.assertEqual(
            self.client_for(old).post(
                "/api/account/devices/register/", {"device_id": "old-phone"}
            ).status_code,
            401,
        )

    @override_settings(SINGLE_DEVICE_LOGIN=True)
    def test_single_device_mode_still_logs_the_others_out(self):
        a, b = self.login("a"), self.login("b")
        self.assertFalse(self.works(a))
        self.assertTrue(self.works(b))

    # --- online status

    def status(self, client, online):
        client.post("/api/profile/status/", {"is_online": online}, format="json")
        self.user.refresh_from_db()
        return self.user.is_online

    def test_online_until_the_last_device_leaves(self):
        a, b = self.login("a"), self.login("b")
        self.assertTrue(self.status(a, True))
        self.assertTrue(self.status(b, True))
        self.assertTrue(self.status(a, False))
        self.assertFalse(self.status(b, False))

    def test_a_dead_phone_does_not_keep_you_online(self):
        a, b = self.login("a"), self.login("b")
        self.status(a, True)
        self.status(b, True)
        gone = timezone.now() - ONLINE_WINDOW - timedelta(seconds=1)
        UserDevice.objects.filter(device_id="a").update(online_at=gone)
        self.assertFalse(self.status(b, False))

    def test_an_open_socket_keeps_a_foreground_device_online(self):
        a = self.login("a")
        self.status(a, True)
        old = timezone.now() - timedelta(seconds=100)
        UserDevice.objects.filter(device_id="a").update(online_at=old)
        keep_device_online(self.user.id, self.device("a").session_id)
        self.assertGreater(self.device("a").online_at, old)
        self.status(a, False)
        keep_device_online(self.user.id, self.device("a").session_id)
        self.assertIsNone(self.device("a").online_at)

    # --- calls, and what one device tells the others

    def test_one_device_disconnecting_leaves_you_reachable(self):
        from chats.utils import clear_call_socket, has_call_socket, mark_call_socket

        mark_call_socket(self.user.id, "chan-a")
        mark_call_socket(self.user.id, "chan-b")
        clear_call_socket(self.user.id, "chan-b")
        self.assertTrue(has_call_socket(self.user.id))
        clear_call_socket(self.user.id, "chan-a")
        self.assertFalse(has_call_socket(self.user.id))

    def test_sent_and_read_reach_your_other_devices(self):
        from chats.utils import notify_new_message

        friend = self.make_user("friend")
        chat = Conversation.objects.create(type="direct")
        for user in (self.user, friend):
            ConversationParticipant.objects.create(conversation=chat, user=user)
        message = Message.objects.create(conversation=chat, sender=self.user, content="hi")
        with mock.patch("chats.utils.broadcast_chat_activity") as activity:
            notify_new_message(message)
        self.assertEqual(
            {c.args[0] for c in activity.call_args_list}, {self.user.id, friend.id}
        )
        with mock.patch("chats.utils.broadcast_inbox_event") as event:
            answer = self.login("f", friend).patch(f"/api/chats/{chat.id}/read/")
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(event.call_args.args[:2], (friend.id, "chat_read"))


class DeviceSocketTests(_Phones, TransactionTestCase):
    def test_only_the_logged_out_device_is_disconnected(self):
        from asgiref.sync import sync_to_async

        from exi_chat_backend.asgi import application

        self.user = self.make_user()
        a, b = self.login("a"), self.login("b")

        async def run():
            sockets = []
            for client in (a, b):
                socket = WebsocketCommunicator(
                    application,
                    f"/ws/calls/?token={client.tokens['access']}",
                    headers=[(b"origin", b"http://localhost"), (b"host", b"localhost")],
                )
                self.assertTrue((await socket.connect())[0])
                sockets.append(socket)
            await sync_to_async(a.post)("/api/auth/logout/", {})
            self.assertIn("session_revoked", await sockets[0].receive_from())
            closed = await sockets[0].receive_output()
            self.assertEqual((closed["type"], closed["code"]), ("websocket.close", 4001))
            self.assertTrue(await sockets[1].receive_nothing())
            await sockets[1].disconnect()

        async_to_sync(run)()
