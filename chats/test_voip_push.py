"""iOS: incoming calls ring through APNs VoIP pushes (CallKit), not FCM."""

import json
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from accounts.models import UserDevice

from .tests import _chat, _token, _user

# A throwaway P-256 key: ES256 signing must really work.
def _p8():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


class _Resp:
    def __init__(self, status_code=200, reason=''):
        self.status_code = status_code
        self._reason = reason
        self.text = json.dumps({'reason': reason}) if reason else ''

    def json(self):
        if not self._reason:
            raise ValueError
        return {'reason': self._reason}


class VoipCallPushTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.me = _user("vcaller")
        self.them = _user("vcallee")
        self.chat = _chat(self.me, self.them)
        self.iphone = UserDevice.objects.create(
            user=self.them, device_id="iphone-1", platform="ios", voip_token="ab" * 32
        )
        self.posts = []
        self.reply = _Resp()

        client = mock.MagicMock()
        client.post.side_effect = self._capture
        patches = [
            override_settings(
                APNS_KEY_ID="KEY1234567",
                APNS_TEAM_ID="TEAM123456",
                APNS_BUNDLE_ID="com.example.exi",
                APNS_AUTH_KEY=_p8(),
                APNS_USE_SANDBOX=True,
            ),
            mock.patch("chats.apns._http_client", return_value=client),
            # No FCM configured: the iPhone must ring anyway.
            mock.patch("chats.utils._load_firebase_service_account", return_value=None),
        ]
        for p in patches:
            p.start() if hasattr(p, "start") else p.enable()
            self.addCleanup(p.stop if hasattr(p, "stop") else p.disable)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")

    def _capture(self, path, content=None, headers=None):
        self.posts.append({"path": path, "body": json.loads(content), "headers": headers})
        return self.reply

    def _dial(self):
        r = self.client.post(
            "/api/calls/", {"chat_id": str(self.chat.id), "call_type": "video"}, format="json"
        )
        self.assertEqual(r.status_code, 201, r.data)
        return r.data

    def test_incoming_call_is_a_voip_push(self):
        call = self._dial()
        self.assertEqual(call["callee_reachability"], "push")
        self.assertEqual(len(self.posts), 1)
        push = self.posts[0]
        self.assertEqual(push["path"], f"/3/device/{'ab' * 32}")
        h = push["headers"]
        self.assertEqual(h["apns-topic"], "com.example.exi.voip")
        self.assertEqual(h["apns-push-type"], "voip")
        self.assertEqual(h["apns-priority"], "10")
        self.assertTrue(int(h["apns-expiration"]) > 0)
        self.assertTrue(h["authorization"].startswith("bearer "))
        body = push["body"]
        self.assertEqual(body["type"], "incoming_call")
        self.assertEqual(body["call_id"], call["id"])
        self.assertEqual(body["call_type"], "video")
        self.assertTrue(body["push_token"])
        self.assertTrue(body["caller_name"])

    def test_cancel_stops_the_ring_on_the_iphone(self):
        call = self._dial()
        self.posts.clear()
        r = self.client.post(f"/api/calls/{call['id']}/end/")
        self.assertIn(r.status_code, (200, 204), getattr(r, "data", None))
        types = [p["body"]["type"] for p in self.posts]
        self.assertEqual(types, ["call_cancelled"])

    def test_accept_sends_no_voip_push(self):
        call = self._dial()
        self.posts.clear()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.them)}")
        r = self.client.post(f"/api/calls/{call['id']}/accept/")
        self.assertEqual(r.status_code, 200, r.data)
        # The phone that answered is running; a VoIP push would make iOS
        # show a phantom call.
        self.assertEqual(self.posts, [])

    def test_dead_token_is_dropped(self):
        self.reply = _Resp(410, "Unregistered")
        self._dial()
        self.iphone.refresh_from_db()
        self.assertEqual(self.iphone.voip_token, "")

    def test_iphone_with_voip_gets_no_fcm_call_alert(self):
        self.iphone.push_token = "fcm-ios"
        self.iphone.save()
        with mock.patch("chats.utils._load_firebase_service_account", return_value={"project_id": "p"}), \
             mock.patch("chats.utils._get_fcm_v1_access_token", return_value="at"), \
             mock.patch("chats.utils.urllib.request.urlopen") as urlopen:
            self._dial()
        sent = [json.loads(c.args[0].data.decode())["message"]["data"]["type"] for c in urlopen.call_args_list]
        self.assertNotIn("incoming_call", sent)

    def test_unconfigured_apns_sends_nothing(self):
        with override_settings(APNS_KEY_ID=""):
            self._dial()
        self.assertEqual(self.posts, [])


class VoipTokenRegistrationTests(APITestCase):
    def test_register_and_move_between_accounts(self):
        a, b = _user("va"), _user("vb")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(a)}")
        r = self.client.post(
            "/api/devices/register/",
            {"device_id": "d1", "platform": "ios", "voip_token": "cd" * 32},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(UserDevice.objects.get(user=a).voip_token, "cd" * 32)

        # Same phone, now signed in as someone else: a must stop ringing.
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(b)}")
        self.client.post(
            "/api/devices/register/",
            {"device_id": "d1", "platform": "ios", "voip_token": "cd" * 32},
            format="json",
        )
        self.assertEqual(UserDevice.objects.get(user=a).voip_token, "")
        self.assertEqual(UserDevice.objects.get(user=b).voip_token, "cd" * 32)

    def test_register_without_voip_keeps_it(self):
        a = _user("vc")
        UserDevice.objects.create(user=a, device_id="d2", platform="ios", voip_token="ef" * 32)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(a)}")
        self.client.post("/api/devices/register/", {"device_id": "d2", "platform": "ios"}, format="json")
        self.assertEqual(UserDevice.objects.get(user=a).voip_token, "ef" * 32)
