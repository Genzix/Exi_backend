import json
from datetime import timedelta

from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from chats.models import Conversation, ConversationParticipant, Message

User = get_user_model()

IN_MEMORY_LAYER = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}


def _user(name):
    return User.objects.create_user(
        username=name, email=f"{name}@example.com", password="Password123!"
    )


def _chat(*users):
    chat = Conversation.objects.create(type="direct")
    for u in users:
        ConversationParticipant.objects.create(conversation=chat, user=u)
    return chat


def _token(user):
    return str(RefreshToken.for_user(user).access_token)


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class MessageHistoryTests(APITestCase):
    def setUp(self):
        self.me = _user("me")
        self.them = _user("them")
        self.chat = _chat(self.me, self.them)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")
        base = timezone.now() - timedelta(hours=1)
        self.msgs = []
        for i in range(7):
            m = Message.objects.create(
                conversation=self.chat, sender=self.them if i % 2 else self.me,
                content=f"m{i}",
            )
            Message.objects.filter(id=m.id).update(created_at=base + timedelta(minutes=i))
            self.msgs.append(m)

    def url(self, query=""):
        return f"/api/chats/{self.chat.id}/messages/{query}"

    def test_without_params_keeps_old_shape(self):
        res = self.client.get(self.url())
        self.assertEqual(res.status_code, 200)
        self.assertIsInstance(res.json(), list)

    def test_newest_page_is_oldest_first(self):
        body = self.client.get(self.url("?limit=3")).json()
        self.assertEqual([m["content"] for m in body["results"]], ["m4", "m5", "m6"])
        self.assertTrue(body["has_more"])
        self.assertEqual(body["next_before"], str(self.msgs[4].id))

    def test_before_walks_back_to_the_start(self):
        body = self.client.get(self.url(f"?limit=3&before={self.msgs[4].id}")).json()
        self.assertEqual([m["content"] for m in body["results"]], ["m1", "m2", "m3"])
        body = self.client.get(self.url(f"?limit=3&before={self.msgs[1].id}")).json()
        self.assertEqual([m["content"] for m in body["results"]], ["m0"])
        self.assertFalse(body["has_more"])
        self.assertIsNone(body["next_before"])

    def test_after_catches_up(self):
        body = self.client.get(self.url(f"?after={self.msgs[4].id}")).json()
        self.assertEqual([m["content"] for m in body["results"]], ["m5", "m6"])
        self.assertFalse(body["has_more"])

    def test_unknown_anchor_is_400(self):
        res = self.client.get(self.url("?before=00000000-0000-0000-0000-000000000000"))
        self.assertEqual(res.status_code, 400)
        res = self.client.get(self.url("?before=not-a-uuid"))
        self.assertEqual(res.status_code, 400)

    def test_cleared_messages_stay_hidden(self):
        ConversationParticipant.objects.filter(user=self.me, conversation=self.chat).update(
            cleared_at=Message.objects.get(id=self.msgs[4].id).created_at
        )
        body = self.client.get(self.url("?limit=50")).json()
        self.assertEqual([m["content"] for m in body["results"]], ["m5", "m6"])

    def test_others_scheduled_message_is_hidden_until_sent(self):
        Message.objects.create(
            conversation=self.chat, sender=self.them, content="later",
            is_scheduled=True, status="scheduled",
            scheduled_for=timezone.now() + timedelta(days=1),
        )
        Message.objects.create(
            conversation=self.chat, sender=self.me, content="mine later",
            is_scheduled=True, status="scheduled",
            scheduled_for=timezone.now() + timedelta(days=1),
        )
        contents = [m["content"] for m in self.client.get(self.url("?limit=50")).json()["results"]]
        self.assertNotIn("later", contents)
        self.assertIn("mine later", contents)
        detail = self.client.get(f"/api/chats/{self.chat.id}/").json()
        self.assertNotIn("later", [m["content"] for m in detail["messages"]])

    def test_messages_carry_sender_id(self):
        body = self.client.get(self.url("?limit=1")).json()
        msg = body["results"][0]
        self.assertEqual(msg["sender_id"], self.msgs[6].sender_id)

    def test_not_a_participant_is_404(self):
        stranger = _user("stranger")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(stranger)}")
        self.assertEqual(self.client.get(self.url("?limit=5")).status_code, 404)


@override_settings(CHANNEL_LAYERS=IN_MEMORY_LAYER)
class ChatSocketTests(TransactionTestCase):
    def setUp(self):
        self.me = _user("me")
        self.them = _user("them")
        self.chat = _chat(self.me, self.them)

    async def _connect(self, path, user):
        from exi_chat_backend.asgi import application

        comm = WebsocketCommunicator(application, f"{path}?token={_token(user)}")
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        return comm

    async def _next(self, comm, wanted):
        """Next frame of type `wanted`, skipping presence chatter."""
        for _ in range(10):
            frame = json.loads(await comm.receive_from(timeout=3))
            if frame["type"] == wanted:
                return frame
        self.fail(f"no {wanted} frame")

    async def test_send_message_reaches_both_and_echoes_client_id_to_sender(self):
        path = f"/ws/chat/{self.chat.id}/"
        mine = await self._connect(path, self.me)
        theirs = await self._connect(path, self.them)
        inbox = await self._connect("/ws/calls/", self.them)

        await mine.send_to(text_data=json.dumps(
            {"action": "send_message", "content": "hi", "client_id": "local-1"}
        ))
        echo = await self._next(mine, "chat_message")
        other = await self._next(theirs, "chat_message")
        self.assertEqual(echo["client_id"], "local-1")
        self.assertNotIn("client_id", other)
        self.assertEqual(other["message"]["content"], "hi")
        self.assertEqual(other["message"]["sender_id"], self.me.id)

        activity = await self._next(inbox, "chat_activity")
        self.assertEqual(activity["chat_id"], str(self.chat.id))

        count = await sync_to_async(Message.objects.filter(conversation=self.chat).count)()
        self.assertEqual(count, 1)
        for c in (mine, theirs, inbox):
            await c.disconnect()

    async def test_bad_frames_and_ping(self):
        comm = await self._connect(f"/ws/chat/{self.chat.id}/", self.me)
        await comm.send_to(text_data="not json")
        self.assertEqual((await self._next(comm, "error"))["type"], "error")
        await comm.send_to(text_data=json.dumps({"action": "ping"}))
        await self._next(comm, "pong")
        await comm.disconnect()

    async def test_stranger_is_refused(self):
        from exi_chat_backend.asgi import application

        stranger = await sync_to_async(_user)("stranger")
        comm = WebsocketCommunicator(
            application, f"/ws/chat/{self.chat.id}/?token={_token(stranger)}"
        )
        connected, _ = await comm.connect()
        self.assertFalse(connected)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    CHANNEL_LAYERS=IN_MEMORY_LAYER,
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class SendMessageTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.me = _user("sender")
        self.them = _user("receiver")
        self.chat = _chat(self.me, self.them)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")
        self.url = f"/api/chats/{self.chat.id}/messages/send/"

    def send(self, **body):
        return self.client.post(self.url, body, format="json")

    def test_a_retry_with_the_same_client_id_makes_no_second_copy(self):
        first = self.send(content="What's app", client_id="m1")
        again = self.send(content="What's app", client_id="m1")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(first.json()["id"], again.json()["id"])
        self.assertEqual(again.json()["client_id"], "m1")
        self.assertEqual(Message.objects.filter(conversation=self.chat).count(), 1)

    def test_without_a_client_id_each_send_is_its_own(self):
        self.send(content="a")
        self.send(content="a")
        self.assertEqual(Message.objects.filter(conversation=self.chat).count(), 2)

    def test_a_failing_notification_does_not_fail_the_send(self):
        from unittest import mock

        with mock.patch("chats.utils.create_notification", side_effect=RuntimeError("push down")):
            res = self.send(content="still sent", client_id="m2")
        self.assertEqual(res.status_code, 201)
        self.assertTrue(Message.objects.filter(content="still sent").exists())

    def test_scheduled_for_holds_the_message(self):
        when = (timezone.now() + timedelta(hours=2)).isoformat()
        res = self.send(content="later", scheduled_for=when)
        self.assertEqual(res.status_code, 201)
        msg = Message.objects.get(content="later")
        self.assertTrue(msg.is_scheduled)
        self.assertEqual(msg.status, "scheduled")

    def test_scheduled_at_is_read_as_scheduled_for(self):
        when = (timezone.now() + timedelta(hours=2)).isoformat()
        self.send(content="older app", scheduled_at=when)
        self.assertTrue(Message.objects.get(content="older app").is_scheduled)

    def test_a_time_already_past_sends_now(self):
        when = (timezone.now() - timedelta(minutes=1)).isoformat()
        self.send(content="late", scheduled_for=when)
        self.assertFalse(Message.objects.get(content="late").is_scheduled)

    def test_a_reply_is_saved_and_quoted(self):
        original = Message.objects.create(conversation=self.chat, sender=self.them, content="Lunch?")
        res = self.send(content="Sure!", reply_to=str(original.id))
        self.assertEqual(res.status_code, 201)
        quote = res.json()["reply_to"]
        self.assertEqual(quote["id"], str(original.id))
        self.assertEqual(quote["content"], "Lunch?")
        self.assertEqual(quote["sender_id"], self.them.id)
        self.assertEqual(Message.objects.get(content="Sure!").reply_to_id, original.id)

    def test_a_reply_to_another_chats_message_is_refused(self):
        other = _chat(self.them, _user("stranger"))
        foreign = Message.objects.create(conversation=other, sender=self.them, content="secret")
        res = self.send(content="hm", reply_to=str(foreign.id))
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Message.objects.filter(content="hm").exists())

    # --- Forwarding --------------------------------------------------------

    def _forward(self, source, **body):
        other = _chat(self.me, _user("friend"))
        url = f"/api/chats/{other.id}/messages/send/"
        return other, self.client.post(
            url, {"content": "", "forwarded_from_id": str(source.id), **body}, format="json"
        )

    def test_a_forwarded_text_keeps_its_words_and_its_origin(self):
        original = Message.objects.create(conversation=self.chat, sender=self.them, content="Pass it on")
        other, res = self._forward(original)
        self.assertEqual(res.status_code, 201)
        copy = Message.objects.get(conversation=other)
        self.assertEqual(copy.content, "Pass it on")
        self.assertEqual(copy.forwarded_from_id, original.id)
        self.assertEqual(copy.sender, self.me)
        self.assertIsNotNone(res.json()["forwarded_from"])

    def test_a_forwarded_card_copies_its_type_and_payload(self):
        payload = '{"name": "Asha", "phone": "+15550100"}'
        original = Message.objects.create(
            conversation=self.chat, sender=self.them, content=payload, message_type="contact"
        )
        other, res = self._forward(original)
        self.assertEqual(res.status_code, 201)
        copy = Message.objects.get(conversation=other)
        self.assertEqual(copy.message_type, "contact")
        self.assertEqual(copy.content, payload)

    def test_a_forwarded_photo_shares_the_file_without_uploading_it_again(self):
        from django.core.files.base import ContentFile

        original = Message(conversation=self.chat, sender=self.them, message_type="image",
                           attachment_name="beach.jpg", attachment_size=4)
        original.attachment.save("beach.jpg", ContentFile(b"jpeg"), save=False)
        original.save()
        self.addCleanup(original.attachment.storage.delete, original.attachment.name)
        other, res = self._forward(original)
        self.assertEqual(res.status_code, 201)
        copy = Message.objects.get(conversation=other)
        self.assertEqual(copy.message_type, "image")
        self.assertEqual(copy.attachment.name, original.attachment.name)
        self.assertEqual(copy.attachment_name, "beach.jpg")

    def test_photos_forwarded_together_arrive_as_one_album(self):
        import uuid as _uuid
        from django.core.files.base import ContentFile

        other = _chat(self.me, _user("pal"))
        url = f"/api/chats/{other.id}/messages/send/"
        album = str(_uuid.uuid4())
        for i in range(2):
            photo = Message(conversation=self.chat, sender=self.them, message_type="image")
            photo.attachment.save(f"p{i}.jpg", ContentFile(b"jpeg"), save=False)
            photo.save()
            self.addCleanup(photo.attachment.storage.delete, photo.attachment.name)
            res = self.client.post(url, {
                "content": "", "forwarded_from_id": str(photo.id),
                "album_id": album, "album_index": i, "album_size": 2,
            }, format="json")
            self.assertEqual(res.status_code, 201)
            self.assertEqual(res.json()["album_index"], i)
        copies = Message.objects.filter(conversation=other).order_by("album_index")
        self.assertEqual([str(m.album_id) for m in copies], [album, album])
        self.assertEqual([m.album_size for m in copies], [2, 2])

    def test_a_bad_album_on_a_forward_is_refused(self):
        from django.core.files.base import ContentFile

        photo = Message(conversation=self.chat, sender=self.them, message_type="image")
        photo.attachment.save("bad.jpg", ContentFile(b"jpeg"), save=False)
        photo.save()
        self.addCleanup(photo.attachment.storage.delete, photo.attachment.name)
        other, res = self._forward(photo, album_id="not-a-uuid")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Message.objects.filter(conversation=other).exists())

    def test_a_purged_file_cannot_be_forwarded(self):
        original = Message.objects.create(
            conversation=self.chat, sender=self.them, message_type="image",
            attachment_purged_at=timezone.now(),
        )
        other, res = self._forward(original)
        self.assertEqual(res.status_code, 410)
        self.assertFalse(Message.objects.filter(conversation=other).exists())

    def test_a_message_from_a_chat_you_are_not_in_cannot_be_forwarded(self):
        elsewhere = _chat(self.them, _user("stranger"))
        secret = Message.objects.create(conversation=elsewhere, sender=self.them, content="secret")
        other, res = self._forward(secret)
        self.assertEqual(res.status_code, 404)
        self.assertFalse(Message.objects.filter(conversation=other).exists())

    def test_a_message_you_deleted_for_yourself_cannot_be_forwarded(self):
        from chats.models import MessageClearance

        original = Message.objects.create(conversation=self.chat, sender=self.them, content="gone")
        MessageClearance.objects.create(message=original, user=self.me, message_hidden=True)
        _, res = self._forward(original)
        self.assertEqual(res.status_code, 404)

    def test_polls_are_not_forwarded(self):
        poll = Message.objects.create(
            conversation=self.chat, sender=self.them, content="{}", message_type="poll"
        )
        _, res = self._forward(poll)
        self.assertEqual(res.status_code, 400)


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class CallLifecycleTests(APITestCase):
    """Calls must never get stuck "live" and block the next one."""

    def setUp(self):
        from chats.models import Call

        self.Call = Call
        self.me = _user("caller")
        self.them = _user("callee")
        self.other = _user("third")
        self.chat = _chat(self.me, self.them)
        self.chat2 = _chat(self.me, self.other)
        self._as(self.me)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def _dial(self, chat=None):
        return self.client.post(
            "/api/calls/",
            {"chat_id": str((chat or self.chat).id), "call_type": "voice"},
            format="json",
        )

    def _age(self, call, **fields):
        self.Call.objects.filter(id=call.id).update(**fields)

    def test_orphaned_ringing_call_is_superseded_by_a_new_dial(self):
        r = self._dial()
        self.assertEqual(r.status_code, 201, r.data)
        # App killed: the cancel never arrives. Dialing again still works.
        r2 = self._dial()
        self.assertEqual(r2.status_code, 201, r2.data)
        self.assertEqual(self.Call.objects.get(id=r.data["id"]).status, "cancelled")

    def test_crashed_active_call_does_not_block(self):
        call = self.Call.objects.create(
            conversation=self.chat, caller=self.me, callee=self.them,
            call_type="voice", status="active",
        )
        old = timezone.now() - timedelta(minutes=5)
        self._age(call, started_at=old, answered_at=old, last_heartbeat_at=old)
        r = self._dial()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.Call.objects.get(id=call.id).status, "ended")

    def test_call_with_live_heartbeat_on_other_device_is_409(self):
        call = self.Call.objects.create(
            conversation=self.chat, caller=self.me, callee=self.them,
            call_type="voice", status="active",
            answered_at=timezone.now(), last_heartbeat_at=timezone.now(),
        )
        r = self._dial(self.chat2)
        self.assertEqual(r.status_code, 409, r.data)
        self.assertEqual(r.data["code"], "already_in_call")
        self.assertEqual(self.Call.objects.get(id=call.id).status, "active")

    def test_callees_dead_call_does_not_make_them_busy(self):
        stuck = self.Call.objects.create(
            conversation=_chat(self.them, self.other), caller=self.them,
            callee=self.other, call_type="voice", status="ringing",
        )
        self._age(stuck, started_at=timezone.now() - timedelta(minutes=10))
        r = self._dial()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.Call.objects.get(id=stuck.id).status, "missed")

    def test_cancel_racing_accept_still_ends_the_call(self):
        r = self._dial()
        call_id = r.data["id"]
        self._as(self.them)
        self.assertEqual(self.client.post(f"/api/calls/{call_id}/accept/").status_code, 200)
        # Caller hung up while still on the ringing screen: sends cancel.
        self._as(self.me)
        r = self.client.post(f"/api/calls/{call_id}/cancel/")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.Call.objects.get(id=call_id).status, "ended")

    def test_leave_endpoints_are_idempotent(self):
        call_id = self._dial().data["id"]
        for path in ("cancel", "end", "cancel"):
            r = self.client.post(f"/api/calls/{call_id}/{path}/")
            self.assertEqual(r.status_code, 200, (path, r.data))
        self.assertEqual(self.Call.objects.get(id=call_id).status, "cancelled")

    def test_accepting_an_expired_ringing_call_is_refused(self):
        call_id = self._dial().data["id"]
        self.Call.objects.filter(id=call_id).update(
            started_at=timezone.now() - timedelta(minutes=5)
        )
        self._as(self.them)
        r = self.client.post(f"/api/calls/{call_id}/accept/")
        self.assertEqual(r.status_code, 409, r.data)
        self.assertEqual(self.Call.objects.get(id=call_id).status, "missed")

    def test_heartbeat_keeps_active_call_alive_and_reaper_closes_dead_ones(self):
        from chats.call_lifecycle import expire_stale_calls

        call_id = self._dial().data["id"]
        self._as(self.them)
        self.client.post(f"/api/calls/{call_id}/accept/")
        old = timezone.now() - timedelta(minutes=2)
        self.Call.objects.filter(id=call_id).update(last_heartbeat_at=old)
        r = self.client.post(f"/api/calls/{call_id}/heartbeat/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(expire_stale_calls(), 0)
        self.assertEqual(self.Call.objects.get(id=call_id).status, "active")

        self.Call.objects.filter(id=call_id).update(last_heartbeat_at=old)
        self.assertEqual(expire_stale_calls(), 1)
        self.assertEqual(self.Call.objects.get(id=call_id).status, "ended")


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class CallLogInChatTests(APITestCase):
    """Every finished call shows up once in its chat, worded per side."""

    def setUp(self):
        from chats.models import Call

        self.Call = Call
        self.me = _user("logcaller")
        self.them = _user("logcallee")
        self.chat = _chat(self.me, self.them)
        self._as(self.me)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def _dial(self, call_type="voice"):
        self._as(self.me)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(
                "/api/calls/",
                {"chat_id": str(self.chat.id), "call_type": call_type},
                format="json",
            )
        self.assertEqual(r.status_code, 201, r.data)
        return r.data["id"]

    def _post(self, user, path):
        self._as(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(path)

    def _logs(self):
        return list(Message.objects.filter(conversation=self.chat, message_type="call"))

    def _unread(self, user):
        return ConversationParticipant.objects.get(conversation=self.chat, user=user).unread_count

    def test_unanswered_call_is_logged_as_missed_and_unread_for_callee(self):
        call_id = self._dial()
        self._post(self.me, f"/api/calls/{call_id}/cancel/")
        logs = self._logs()
        self.assertEqual(len(logs), 1)
        log = logs[0]
        self.assertEqual(log.sender_id, self.me.id)
        self.assertEqual(str(log.call_id), str(call_id))
        self.assertGreaterEqual(log.created_at, self.Call.objects.get(id=call_id).ended_at)
        self.assertEqual(self._unread(self.them), 1)
        self.assertEqual(self._unread(self.me), 0)

        self._as(self.them)
        r = self.client.get(f"/api/chats/{self.chat.id}/messages/")
        self.assertEqual(r.status_code, 200)
        rows = r.data["results"] if isinstance(r.data, dict) and "results" in r.data else r.data
        if isinstance(rows, dict):
            rows = rows.get("messages", [])
        entry = next(m for m in rows if m["message_type"] == "call")
        self.assertEqual(entry["call_log"]["outcome"], "missed")
        self.assertEqual(entry["call_log"]["call_type"], "voice")
        self.assertEqual(entry["call_log"]["caller_id"], self.me.id)

    def test_answered_call_is_logged_with_duration_and_not_unread(self):
        call_id = self._dial("video")
        self._post(self.them, f"/api/calls/{call_id}/accept/")
        self.Call.objects.filter(id=call_id).update(
            answered_at=timezone.now() - timedelta(seconds=151)
        )
        self._post(self.them, f"/api/calls/{call_id}/end/")
        (log,) = self._logs()
        self.assertEqual(log.status, "read")
        self.assertEqual(log.content, "📞 Video call · 2:31")
        self.assertEqual(self._unread(self.them), 0)

    def test_declined_call_is_logged_as_declined(self):
        call_id = self._dial()
        self._post(self.them, f"/api/calls/{call_id}/reject/")
        from chats.call_messages import call_log_payload

        (log,) = self._logs()
        self.assertEqual(call_log_payload(log.call)["outcome"], "declined")
        self.assertEqual(self._unread(self.them), 0)

    def test_repeat_hangups_and_reaper_log_the_call_once(self):
        from chats.call_lifecycle import expire_stale_calls
        from chats.call_messages import log_call_in_chat

        call_id = self._dial()
        self._post(self.me, f"/api/calls/{call_id}/cancel/")
        self._post(self.me, f"/api/calls/{call_id}/cancel/")
        log_call_in_chat(call_id)
        with self.captureOnCommitCallbacks(execute=True):
            expire_stale_calls()
        self.assertEqual(len(self._logs()), 1)

    def test_ring_timeout_reaper_logs_a_missed_call(self):
        from chats.call_lifecycle import expire_stale_calls

        call_id = self._dial()
        self.Call.objects.filter(id=call_id).update(
            started_at=timezone.now() - timedelta(minutes=5)
        )
        with self.captureOnCommitCallbacks(execute=True):
            expire_stale_calls()
        (log,) = self._logs()
        self.assertEqual(log.content, "📞 Missed voice call")

    def test_three_missed_calls_make_three_logs(self):
        for _ in range(3):
            call_id = self._dial()
            self._post(self.me, f"/api/calls/{call_id}/cancel/")
        self.assertEqual(len(self._logs()), 3)
        self.assertEqual(self._unread(self.them), 3)


class IceServersAudioTests(APITestCase):
    def setUp(self):
        self.me = _user("me")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")

    def test_sends_default_call_audio(self):
        res = self.client.get("/api/calls/ice-servers/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("ice_servers", res.data)
        audio = res.data["audio"]
        self.assertEqual(audio["android_processing"], "software")
        self.assertTrue(audio["fec"])
        self.assertTrue(audio["dtx"])
        self.assertEqual(audio["max_average_bitrate"], 32000)

    @override_settings(CALL_AUDIO={
        "android_processing": "hardware",
        "android_overrides": ["google pixel"],
        "dtx": False,
        "unknown": "dropped",
    })
    def test_server_overrides_are_sent(self):
        audio = self.client.get("/api/calls/ice-servers/").data["audio"]
        self.assertEqual(audio["android_processing"], "hardware")
        self.assertEqual(audio["android_overrides"], ["google pixel"])
        self.assertFalse(audio["dtx"])
        self.assertTrue(audio["fec"])
        self.assertNotIn("unknown", audio)


@override_settings(CHANNEL_LAYERS=IN_MEMORY_LAYER)
class OfflineCalleeTests(TransactionTestCase):
    """A call to someone who is offline still reaches them if they come back
    while it rings, and the caller can tell "Calling…" from "Ringing…"."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.me = _user("caller")
        self.them = _user("callee")
        self.chat = _chat(self.me, self.them)

    async def _connect(self, user):
        from exi_chat_backend.asgi import application

        comm = WebsocketCommunicator(application, f"/ws/calls/?token={_token(user)}")
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        return comm

    async def _next(self, comm, wanted):
        for _ in range(10):
            frame = json.loads(await comm.receive_from(timeout=3))
            if frame["type"] == wanted:
                return frame
        self.fail(f"no {wanted} frame")

    @sync_to_async
    def _dial(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")
        return client.post(
            "/api/calls/",
            {"chat_id": str(self.chat.id), "call_type": "voice"},
            format="json",
        )

    async def test_offline_callee_gets_call_on_connect_and_caller_hears_ringing(self):
        caller = await self._connect(self.me)
        r = await self._dial()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["callee_reachability"], "offline")
        out = await self._next(caller, "outgoing_call")
        self.assertEqual(out["call"]["callee_reachability"], "offline")

        callee = await self._connect(self.them)
        incoming = await self._next(callee, "incoming_call")
        self.assertEqual(incoming["call"]["id"], r.data["id"])
        ringing = await self._next(caller, "call_ringing")
        self.assertEqual(ringing["call"]["id"], r.data["id"])
        for c in (caller, callee):
            await c.disconnect()

    async def test_online_callee_is_reported_online(self):
        caller = await self._connect(self.me)
        callee = await self._connect(self.them)
        r = await self._dial()
        self.assertEqual(r.data["callee_reachability"], "online")
        await self._next(callee, "incoming_call")
        await self._next(caller, "call_ringing")
        await callee.disconnect()

        # Gone again: the next call is reported offline.
        from chats.utils import has_call_socket

        self.assertFalse(await sync_to_async(has_call_socket)(self.them.id))
        await caller.disconnect()

    async def test_expired_ringing_call_is_not_redelivered(self):
        from chats.models import Call

        r = await self._dial()
        await sync_to_async(
            Call.objects.filter(id=r.data["id"]).update
        )(started_at=timezone.now() - timedelta(minutes=5))
        callee = await self._connect(self.them)
        self.assertTrue(await callee.receive_nothing(timeout=0.5))
        await callee.disconnect()


class CallRingingEndpointTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.me = _user("caller")
        self.them = _user("callee")
        self.chat = _chat(self.me, self.them)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def test_only_callee_can_report_ringing(self):
        self._as(self.me)
        call_id = self.client.post(
            "/api/calls/", {"chat_id": str(self.chat.id), "call_type": "voice"}, format="json"
        ).data["id"]
        self.assertEqual(self.client.post(f"/api/calls/{call_id}/ringing/").status_code, 403)
        self._as(self.them)
        r = self.client.post(f"/api/calls/{call_id}/ringing/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["status"], "ringing")


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class ClosedAppCallPushTests(APITestCase):
    """A callee whose app is closed must still ring: the wake-up push is
    data-only on Android, and the phone can report ringing / decline from
    the push itself, with no signed-in session."""

    def setUp(self):
        from unittest import mock

        from accounts.models import UserDevice
        from chats.models import Call

        self.Call = Call
        self.me = _user("pcaller")
        self.them = _user("pcallee")
        self.chat = _chat(self.me, self.them)
        UserDevice.objects.create(
            user=self.them, device_id="phone-1", platform="android", push_token="fcm-tok"
        )
        self.sent = []
        sa = {"project_id": "exi-test"}
        patches = [
            mock.patch("chats.utils._load_firebase_service_account", return_value=sa),
            mock.patch("chats.utils._get_fcm_v1_access_token", return_value="at"),
            mock.patch("chats.utils.urllib.request.urlopen", side_effect=self._capture),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")

    def _capture(self, req, timeout=None):
        from unittest import mock

        self.sent.append(json.loads(req.data.decode())["message"])
        return mock.MagicMock()

    def _dial(self):
        r = self.client.post(
            "/api/calls/", {"chat_id": str(self.chat.id), "call_type": "voice"}, format="json"
        )
        self.assertEqual(r.status_code, 201, r.data)
        return r.data

    def _incoming(self):
        return next(m for m in self.sent if m["data"]["type"] == "incoming_call")

    def test_incoming_call_push_is_data_only_for_android(self):
        call = self._dial()
        self.assertEqual(call["callee_reachability"], "push")
        msg = self._incoming()
        self.assertNotIn("notification", msg)  # else Android never wakes the app
        self.assertEqual(msg["android"]["priority"], "HIGH")
        ttl = int(msg["android"]["ttl"].rstrip("s"))
        self.assertTrue(0 < ttl <= 60)
        self.assertTrue(msg["data"]["push_token"])
        self.assertTrue(int(msg["data"]["expires_at"]) > 0)
        # iOS still gets a visible, time-sensitive alert.
        aps = msg["apns"]["payload"]["aps"]
        self.assertEqual(aps["interruption-level"], "time-sensitive")
        self.assertIn("alert", aps)

    def test_push_action_ringing_needs_no_jwt(self):
        call = self._dial()
        token = self._incoming()["data"]["push_token"]
        self.client.credentials()
        r = self.client.post(
            f"/api/calls/{call['id']}/push-action/",
            {"token": token, "action": "ringing"}, format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["status"], "ringing")

    def test_push_action_decline_rejects_the_call(self):
        call = self._dial()
        token = self._incoming()["data"]["push_token"]
        self.client.credentials()
        r = self.client.post(
            f"/api/calls/{call['id']}/push-action/",
            {"token": token, "action": "decline"}, format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.Call.objects.get(id=call["id"]).status, "rejected")

    def test_push_action_rejects_forged_or_foreign_token(self):
        from chats.utils import make_call_push_token

        call = self._dial()
        self.client.credentials()
        url = f"/api/calls/{call['id']}/push-action/"
        bad = self.client.post(url, {"token": "nope", "action": "decline"}, format="json")
        self.assertEqual(bad.status_code, 403)
        # A valid token for the caller can't reject on the callee's behalf
        # through someone else's call id either.
        other = self.Call.objects.create(
            conversation=self.chat, caller=self.me, callee=self.them,
            call_type="voice", status="ringing",
        )
        foreign = make_call_push_token(other, self.them.id)
        r = self.client.post(url, {"token": foreign, "action": "decline"}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.Call.objects.get(id=call["id"]).status, "ringing")

    def test_register_without_token_keeps_existing_push_token(self):
        from accounts.models import UserDevice

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.them)}")
        r = self.client.post(
            "/api/devices/register/",
            {"device_id": "phone-1", "platform": "android"}, format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(UserDevice.objects.get(device_id="phone-1").push_token, "fcm-tok")


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class GroupCreateTests(APITestCase):
    """A group made with POST groups/ must show up in GET chats/."""

    def setUp(self):
        self.me = _user("owner")
        self.friend = _user("friend")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")

    def test_chat_list_participants_carry_user_id(self):
        _chat(self.me, self.friend)
        rows = self.client.get("/api/chats/").json()
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        self.assertEqual(rows[0]["participants"][0]["id"], self.friend.id)

    def test_created_group_is_addressable_and_listed(self):
        res = self.client.post(
            "/api/groups/",
            {"name": "Trip", "member_ids": [self.friend.id]},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        body = res.json()
        self.assertEqual(body["id"], body["group_id"])
        self.assertTrue(body["is_group"])
        rows = self.client.get("/api/chats/").json()
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        self.assertIn(body["group_id"], [r["conversation_id"] for r in rows])

    def test_members_by_exi_id(self):
        res = self.client.post(
            "/api/groups/",
            {"name": "Trip", "member_ids": [self.friend.exi_id.lower()]},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["member_count"], 2)

    def test_unresolvable_members_are_refused_not_a_solo_group(self):
        before = Conversation.objects.filter(type="group").count()
        res = self.client.post(
            "/api/groups/", {"name": "Trip", "member_ids": [999999]}, format="json"
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Conversation.objects.filter(type="group").count(), before)


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class FirstContactCallPermissionTests(APITestCase):
    """Calls are directional: the callee's grant decides, not the caller's.

    A new user reached through an exi ID keeps "messages only" by default;
    once the other person lets them call, they must be able to, without
    first having to open calls on their own side too.
    """

    def setUp(self):
        import tempfile
        from unittest import mock

        from django.core.cache import cache

        from chats import chat_permissions

        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        patcher = mock.patch.object(chat_permissions, "CHAT_PERMS_DIR", self._dir.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        cache.clear()
        self.addCleanup(cache.clear)
        self.perms = chat_permissions

        self.newbie = _user("newbie")
        self.friend = _user("friend")
        self.chat = _chat(self.newbie, self.friend)
        # Started through the friend's exi ID: messages only, both ways.
        chat_permissions.apply_contact_connection_permissions(
            self.chat.id, self.newbie.id, self.friend.id, source="exi_id"
        )

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def _dial(self, user, call_type="voice"):
        self._as(user)
        return self.client.post(
            "/api/calls/",
            {"chat_id": str(self.chat.id), "call_type": call_type},
            format="json",
        )

    def _allow_calls(self, user):
        self._as(user)
        r = self.client.patch(
            f"/api/chats/{self.chat.id}/permissions/",
            {"calls_enabled": True, "media_enabled": False},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)

    def test_no_one_can_call_before_anyone_allows_it(self):
        self.assertEqual(self._dial(self.newbie).status_code, 400)
        self.assertEqual(self._dial(self.friend).status_code, 400)

    def test_new_user_can_call_once_the_other_side_allows_it(self):
        self._allow_calls(self.friend)
        r = self._dial(self.newbie)
        self.assertEqual(r.status_code, 201, r.data)

    def test_allowing_calls_does_not_let_you_call_them(self):
        # The friend let the newbie call; that says nothing about the
        # newbie letting the friend call back.
        self._allow_calls(self.friend)
        self.assertEqual(self._dial(self.friend).status_code, 400)

    def test_one_calls_switch_covers_video(self):
        self._allow_calls(self.friend)
        r = self._dial(self.newbie, call_type="video")
        self.assertEqual(r.status_code, 201, r.data)

    def test_setup_sheet_calls_choice_covers_video(self):
        self.perms.complete_chat_permission_setup(
            self.chat.id, self.friend.id, action="allow_selected",
            calls_enabled=True, media_enabled=False,
        )
        r = self._dial(self.newbie, call_type="video")
        self.assertEqual(r.status_code, 201, r.data)

    def test_explicit_video_choice_is_kept(self):
        self._as(self.friend)
        self.client.patch(
            f"/api/chats/{self.chat.id}/permissions/",
            {"calls_enabled": True, "video_calls_enabled": False},
            format="json",
        )
        self.assertEqual(self._dial(self.newbie, call_type="video").status_code, 400)
        self.assertEqual(self._dial(self.newbie).status_code, 201)

    def test_repair_command_turns_on_video_left_off(self):
        from io import StringIO

        from django.core.management import call_command

        record = self.perms.get_chat_permissions_record(self.chat.id)
        record["participants"][str(self.friend.id)]["calls_enabled"] = True
        self.perms.save_chat_permissions_record(self.chat.id, record)
        out = StringIO()
        call_command("repair_call_permissions", stdout=out)
        self.assertIn("Would repair 1", out.getvalue())
        self.assertEqual(self._dial(self.newbie, call_type="video").status_code, 400)
        call_command("repair_call_permissions", "--apply", stdout=StringIO())
        self.assertEqual(self._dial(self.newbie, call_type="video").status_code, 201)


class PermissionRequestLifecycleTests(FirstContactCallPermissionTests):
    """A request is shown once and answered once: Allow or Not now closes
    it, and asking again while it is open adds nothing to the chat."""

    def _ask(self, user, permission="calls"):
        self._as(user)
        return self.client.post(
            f"/api/chats/{self.chat.id}/permissions/ask/",
            {"permission": permission},
            format="json",
        )

    def _friend_sees_request(self, key="other_asked_calls"):
        self._as(self.friend)
        r = self.client.get(f"/api/chats/{self.chat.id}/permissions/")
        return r.data["permissions"][key]

    def _system_messages(self):
        return Message.objects.filter(conversation=self.chat, message_type="system").count()

    def test_allowing_closes_the_request(self):
        self.assertEqual(self._ask(self.newbie).data["status"], "requested")
        self.assertTrue(self._friend_sees_request())
        self._allow_calls(self.friend)
        self.assertFalse(self._friend_sees_request())
        record = self.perms.get_chat_permissions_record(self.chat.id)
        self.assertFalse(record["participants"][str(self.newbie.id)]["calls_requested"])

    def test_not_now_closes_the_request(self):
        self._ask(self.newbie)
        self._as(self.friend)
        r = self.client.post(
            f"/api/chats/{self.chat.id}/permissions/decline/",
            {"permission": "calls"},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(self._friend_sees_request())

    def test_asking_twice_posts_one_message(self):
        self._ask(self.newbie)
        r = self._ask(self.newbie)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["status"], "already_requested")
        self.assertEqual(self._system_messages(), 1)

    def test_asking_again_after_not_now_waits_for_cooldown(self):
        self._ask(self.newbie)
        self._as(self.friend)
        self.client.post(
            f"/api/chats/{self.chat.id}/permissions/decline/",
            {"permission": "calls"},
            format="json",
        )
        r = self._ask(self.newbie)
        self.assertEqual(r.status_code, 429, r.data)
        self.assertFalse(self._friend_sees_request())

    def test_asking_for_what_is_allowed_does_nothing(self):
        self._allow_calls(self.friend)
        r = self._ask(self.newbie)
        self.assertEqual(r.data["status"], "already_allowed")
        self.assertEqual(self._system_messages(), 0)

    def test_media_request_is_separate(self):
        self._ask(self.newbie, "media")
        self._allow_calls(self.friend)
        self.assertTrue(self._friend_sees_request("other_asked_media"))
