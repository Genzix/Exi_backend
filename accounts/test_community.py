"""The Exi Help boards: requests for help and things given away."""
import io
import shutil
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image
from rest_framework.test import APIClient, APITestCase

from accounts import community
from accounts.models import BlockedUser
from accounts.serializers import get_tokens
from chats.models import Message, Notification

User = get_user_model()
HELP = "/api/community/offer-help/"
GIVE = "/api/giveaways/"
HERE = {"lat": 13.2172, "lng": 79.1003}
# About 1.1 km north of HERE.
NEAR = {"lat": 13.2272, "lng": 79.1003}


def photo(name="p.png", gps=False):
    out = io.BytesIO()
    exif = Image.Exif()
    if gps:
        exif.get_ifd(0x8825)[1] = "N"
        exif[0x010F] = "PhoneMaker"
    Image.new("RGB", (40, 30), "red").save(out, format="JPEG", exif=exif)
    return SimpleUploadedFile(name, out.getvalue(), content_type="image/jpeg")


@override_settings(SECURE_SSL_REDIRECT=False)
class CommunityTests(APITestCase):
    def setUp(self):
        cache.clear()
        root = tempfile.mkdtemp(prefix="exi-test-community-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for name in ("OFFER_HELP_DIR", "GIVEAWAYS_DIR"):
            p = mock.patch.object(community, name, f"{root}/{name}")
            p.start()
            self.addCleanup(p.stop)
        from chats import chat_permissions

        p = mock.patch.object(chat_permissions, "CHAT_PERMS_DIR", root)
        p.start()
        self.addCleanup(p.stop)
        media = override_settings(MEDIA_ROOT=f"{root}/media")
        media.enable()
        self.addCleanup(media.disable)
        self.asker, self.ask = self.person("Asker", "+919876500001")
        self.helper, self.help = self.person("Helper", "+919876500002")
        self.other, self.look = self.person("Other", "+919876500003")

    def person(self, name, phone):
        user = User.objects.create_user(
            username=name, email=f"{name}@example.com", phone=phone, password="x",
            display_name=name,
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {get_tokens(user)['access']}")
        return user, client

    def request_help(self, **extra):
        res = self.ask.post(
            HELP,
            {"title": "Need petrol", "description": "Near the cafe",
             "category": "fuel_bike", "urgency": "now", **HERE, **extra},
            format="multipart",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def give(self, **extra):
        return self.ask.post(
            GIVE,
            {"kind": "item", "title": "Desk lamp", "category": "home",
             "condition": "Like New", **HERE, **extra},
            format="multipart",
        )

    def test_a_request_shows_with_photos_urgency_and_distance(self):
        self.request_help(photo_1=photo(gps=True), photo_2=photo())
        offer = self.help.get(HELP, {"board": "true", **NEAR}).data["offers"][0]
        self.assertEqual(offer["category"], "fuel_bike")
        self.assertTrue(offer["is_urgent"])
        self.assertFalse(offer["is_mine"])
        self.assertEqual(offer["creator_name"], "Asker")
        # To the kilometre: the exact distance waits for the address.
        self.assertEqual(offer["distance_km"], 1.0)
        self.assertEqual(len(offer["photo_urls"]), 2)
        # Nobody learns exactly where the person is.
        self.assertNotIn("position", offer)
        self.assertNotIn(str(HERE["lat"]), str(offer))
        stored = community.get_help_offer(offer["id"])["photos"][0]
        from django.core.files.storage import default_storage

        with Image.open(default_storage.open(stored)) as kept:
            self.assertEqual(len(kept.getexif()), 0)

    def test_old_json_requests_still_work(self):
        res = self.ask.post(HELP, {"title": "Tutor", "city": "Chittoor"}, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertIsNone(res.data["distance_km"])
        self.assertFalse(res.data["is_urgent"])
        self.assertEqual(self.help.get(HELP, {"city": "chitt"}).data["count"], 1)
        # A record saved before photos, urgency and positions existed.
        path = f"{community.OFFER_HELP_DIR}/{res.data['id']}.json"
        rec = community._read_json(path)
        for key in ("photos", "position", "urgency", "accepted_helper_id"):
            del rec[key]
        community._write_json(path, rec)
        self.assertEqual(self.help.get(HELP, NEAR).data["offers"][0]["photo_urls"], [])

    def test_a_category_can_be_the_posters_own(self):
        own = self.request_help(category="other", category_label="  Pet \n grooming ")
        self.assertEqual(own["category_label"], "Pet grooming")
        listed = self.request_help(category="blood", category_label="ignored")
        self.assertEqual((listed["category"], listed["category_label"]), ("blood", ""))
        item = self.give(photo_1=photo(), category="other", category_label="x" * 99).data
        self.assertEqual(item["category_label"], "x" * community.MAX_CATEGORY_LABEL)

    def test_bad_photos_are_refused(self):
        bad = SimpleUploadedFile("x.jpg", b"not a picture", content_type="image/jpeg")
        for extra in (
            {"photo_1": bad},
            {f"photo_{i}": photo() for i in range(5)},
        ):
            res = self.ask.post(HELP, {"title": "Help", **extra}, format="multipart")
            self.assertEqual(res.status_code, 400)
        self.assertEqual(self.ask.get(HELP).data["count"], 0)

    def test_offering_accepting_and_resolving(self):
        oid = self.request_help()["id"]
        url = f"{HELP}{oid}/"
        self.assertEqual(self.ask.post(f"{url}respond/").status_code, 400)
        res = self.help.post(f"{url}respond/", NEAR, format="json")
        self.assertTrue(res.data["has_responded"])
        self.assertNotIn("position", res.data["responders"][0])
        told = Notification.objects.get(recipient=self.asker)
        self.assertEqual(told.data["sender_exi_id"], self.helper.exi_id)

        helpers = self.ask.get(url).data["helpers"]
        self.assertEqual(helpers[0]["name"], "Helper")
        self.assertEqual(helpers[0]["distance_km"], 1.1)
        self.assertEqual(helpers[0]["completed_helps"], 0)
        # Others can't see who offered, nor answer for the person who asked.
        self.assertEqual(self.look.get(url).data["helpers"], [])
        decide = f"{url}responders/{self.helper.id}/"
        self.assertEqual(
            self.look.post(decide, {"action": "accept"}, format="json").status_code, 403
        )
        self.assertEqual(
            self.ask.post(decide, {"action": "maybe"}, format="json").status_code, 400
        )

        res = self.ask.post(decide, {"action": "accept"}, format="json")
        self.assertEqual(res.data["status"], "in_progress")
        self.assertTrue(res.data["helpers"][0]["accepted"])
        self.assertTrue(Notification.objects.filter(recipient=self.helper).exists())
        # Taken: off everyone's board but the asker's, until resolved.
        board = {"board": "true"}
        self.assertEqual(self.look.get(HELP, board).data["count"], 0)
        self.assertEqual(self.ask.get(HELP, board).data["count"], 1)
        self.ask.patch(url, {"status": "completed"}, format="json")
        self.assertEqual(self.ask.get(HELP, board).data["count"], 0)

        again = self.request_help()["id"]
        self.help.post(f"{HELP}{again}/respond/")
        self.assertEqual(
            self.ask.get(f"{HELP}{again}/").data["helpers"][0]["completed_helps"], 1
        )

    def test_declining_removes_the_offer(self):
        oid = self.request_help()["id"]
        self.help.post(f"{HELP}{oid}/respond/")
        res = self.ask.post(
            f"{HELP}{oid}/responders/{self.helper.id}/", {"action": "decline"}, format="json"
        )
        self.assertEqual(res.data["helpers"], [])
        self.assertEqual(res.data["status"], "open")

    def test_blocked_people_do_not_meet(self):
        oid = self.request_help()["id"]
        gid = self.give(photo_1=photo()).data["id"]
        BlockedUser.objects.create(blocker=self.asker, blocked=self.helper)
        self.assertEqual(self.help.get(HELP).data["count"], 0)
        self.assertEqual(self.help.get(GIVE).data["count"], 0)
        self.assertEqual(self.help.post(f"{HELP}{oid}/respond/").status_code, 404)
        self.assertEqual(self.help.post(f"{GIVE}{gid}/enter/").status_code, 404)

    def test_an_item_is_asked_for_and_given(self):
        self.assertEqual(self.give().status_code, 400)  # a photo is needed
        item = self.give(photo_1=photo()).data
        url = f"{GIVE}{item['id']}/"
        shown = self.help.get(GIVE, {"kind": "item", **NEAR}).data["giveaways"][0]
        self.assertEqual(shown["condition"], "Like New")
        self.assertEqual(shown["distance_km"], 1.1)
        self.assertEqual(len(shown["photo_urls"]), 1)

        self.help.post(f"{url}enter/")
        self.help.post(f"{url}enter/")
        self.assertEqual(Notification.objects.filter(recipient=self.asker).count(), 1)
        self.assertTrue(self.help.get(url).data["has_entered"])
        self.assertEqual(self.ask.post(f"{url}draw/").status_code, 400)

        given = {"status": "given"}
        self.assertEqual(self.help.patch(url, given, format="json").status_code, 403)
        self.assertEqual(self.ask.patch(url, given, format="json").data["status"], "given")
        self.assertEqual(self.look.post(f"{url}enter/").status_code, 400)
        self.assertEqual(self.ask.delete(url).status_code, 200)

    def test_an_item_can_have_several_photos(self):
        limit = community.MAX_ITEM_PHOTOS
        sent = {f"photo_{i + 1}": photo() for i in range(limit)}
        self.assertEqual(len(self.give(**sent).data["photo_urls"]), limit)
        sent = {f"photo_{i + 1}": photo() for i in range(limit + 1)}
        self.assertEqual(self.give(**sent).status_code, 400)

    @staticmethod
    def names(post):
        return [url.rsplit("/", 1)[-1] for url in post["photo_urls"]]

    def test_editing_a_request(self):
        from django.core.files.storage import default_storage

        made = self.request_help(photo_1=photo(), photo_2=photo())
        url = f"{HELP}{made['id']}/"
        self.help.post(f"{url}respond/")
        dropped, kept = community.get_help_offer(made["id"])["photos"]
        edit = {"title": "Need diesel", "urgency": "", "location": "Main gate",
                "keep_photos": f"{self.names(made)[1]},../../secret.jpg"}
        self.assertEqual(self.help.patch(url, edit, format="json").status_code, 403)

        res = self.ask.patch(url, {**edit, "photo_1": photo()}, format="multipart")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["title"], "Need diesel")
        self.assertEqual(res.data["description"], "Near the cafe")
        self.assertIsNone(res.data["urgency"])
        self.assertFalse(res.data["is_urgent"])
        self.assertEqual(len(res.data["photo_urls"]), 2)
        self.assertEqual(self.names(res.data)[0], self.names(made)[1])
        self.assertFalse(default_storage.exists(dropped))
        self.assertTrue(default_storage.exists(kept))
        # Who offered, and where it is, stay as they were.
        rec = community.get_help_offer(made["id"])
        self.assertEqual(len(rec["responders"]), 1)
        self.assertEqual(list(rec["position"]), [HERE["lat"], HERE["lng"]])

        # Too many, counting those already there: nothing changes.
        more = {f"photo_{i}": photo() for i in range(3)}
        self.assertEqual(self.ask.patch(url, more, format="multipart").status_code, 400)
        # Not mentioned: photos stay. Empty: they go.
        res = self.ask.patch(url, {"title": "Petrol"}, format="json")
        self.assertEqual(len(res.data["photo_urls"]), 2)
        res = self.ask.patch(url, {"keep_photos": ""}, format="json")
        self.assertEqual(res.data["photo_urls"], [])

        self.ask.patch(url, {"status": "completed"}, format="json")
        res = self.ask.patch(url, {"title": "Late"}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_an_offer_made_during_a_photo_edit_is_kept(self):
        oid = self.request_help()["id"]
        real = community.save_photos

        def slow(files, limit):
            self.help.post(f"{HELP}{oid}/respond/")
            return real(files, limit)

        with mock.patch.object(community, "save_photos", slow):
            res = self.ask.patch(f"{HELP}{oid}/", {"photo_1": photo()}, format="multipart")
        self.assertEqual(len(res.data["photo_urls"]), 1)
        self.assertEqual(len(community.get_help_offer(oid)["responders"]), 1)

    def test_editing_an_item(self):
        made = self.give(photo_1=photo()).data
        url = f"{GIVE}{made['id']}/"
        edit = {"title": "Floor lamp", "condition": "New", "category": "other",
                "category_label": "Lighting"}
        self.assertEqual(self.help.patch(url, edit, format="json").status_code, 403)
        res = self.ask.patch(url, edit, format="json")
        self.assertEqual(
            [res.data[k] for k in ("title", "prize", "condition", "category_label")],
            ["Floor lamp", "Floor lamp", "New", "Lighting"],
        )
        self.assertEqual(self.names(res.data), self.names(made))
        # An item always has a photo; its only one can be swapped.
        gone = {"keep_photos": ""}
        self.assertEqual(self.ask.patch(url, gone, format="json").status_code, 400)
        res = self.ask.patch(url, {**gone, "photo_1": photo()}, format="multipart")
        self.assertEqual(len(res.data["photo_urls"]), 1)
        self.assertNotEqual(self.names(res.data), self.names(made))
        self.assertEqual(self.ask.patch(url, {"title": " "}, format="json").status_code, 400)

        self.ask.patch(url, {"status": "given"}, format="json")
        self.assertEqual(self.ask.patch(url, edit, format="json").status_code, 400)

    def offer(self, oid, client=None, **body):
        return (client or self.help).post(f"{HELP}{oid}/respond/", body, format="json")

    def told(self, user, kind):
        return Notification.objects.filter(recipient=user, data__type=kind).count()

    def test_no_chat_until_the_asker_accepts_then_the_offer_opens_it(self):
        made = self.request_help(photo_1=photo())
        oid = made["id"]
        words = {"message": "On my way", "client_id": "c1"}
        with mock.patch("chats.utils.send_push_to_user") as push:
            res = self.offer(oid, **words)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["my_offer"], "pending")
        # Nothing in any chat, and no way to start one, on either side.
        self.assertIsNone(res.data["chat_id"])
        self.assertEqual(res.data["creator_exi_id"], "")
        self.assertEqual(Message.objects.count(), 0)
        self.assertEqual(push.call_count, 1)
        self.assertEqual(self.told(self.asker, "offer_help_response"), 1)
        card = self.ask.get(f"{HELP}{oid}/").data["helpers"][0]
        self.assertEqual((card["message"], card["exi_id"]), ("On my way", ""))
        self.assertNotIn("chat_pending", res.data["responders"][0])
        # A retry is the same offer.
        self.offer(oid, **words)
        self.assertEqual(self.told(self.asker, "offer_help_response"), 1)
        # What they wrote is for the asker alone.
        seen = self.look.get(f"{HELP}{oid}/").data
        self.assertEqual((seen["responders"], seen["creator_exi_id"]), ([], ""))

        decide = f"{HELP}{oid}/responders/{self.helper.id}/"
        res = self.ask.post(decide, {"action": "accept"}, format="json")
        self.assertEqual(res.data["helpers"][0]["exi_id"], self.helper.exi_id)
        self.assertEqual(
            self.help.get(f"{HELP}{oid}/").data["creator_exi_id"], self.asker.exi_id
        )
        # The helper's offer, from them, opens the chat, tagged with the request.
        msg = Message.objects.get()
        self.assertEqual((msg.sender, msg.content), (self.helper, "On my way"))
        self.assertEqual(res.data["chat_id"], str(msg.conversation_id))
        page = self.ask.get(f"/api/chats/{res.data['chat_id']}/messages/").json()
        rows = page["results"] if isinstance(page, dict) else page
        tag = rows[0]["community_post"]
        self.assertEqual((tag["kind"], tag["post_id"]), ("help", oid))
        self.assertEqual((tag["title"], tag["owner_id"]), ("Need petrol", self.asker.id))
        self.assertTrue(tag["photo_url"])
        self.assertNotIn("photo_path", tag)

        # Taken back and accepted again: still only the one message.
        self.offer(oid, self.look)
        self.ask.post(
            f"{HELP}{oid}/responders/{self.other.id}/", {"action": "accept"}, format="json"
        )
        self.ask.post(decide, {"action": "accept"}, format="json")
        self.assertEqual(Message.objects.filter(sender=self.helper).count(), 1)
        # The one not accepted gets no chat and no exi ID.
        helpers = {h["user_id"]: h for h in self.ask.get(f"{HELP}{oid}/").data["helpers"]}
        self.assertEqual(helpers[self.other.id]["exi_id"], "")
        self.assertFalse(Message.objects.filter(sender=self.other).exists())

    def test_a_later_message_can_be_tagged_with_the_post(self):
        item = self.give(photo_1=photo()).data
        res = self.help.post(f"{GIVE}{item['id']}/enter/", {"message": "Mine?"}, format="json")
        url = f"/api/chats/{res.data['chat_id']}/messages/send/"
        ref = {"kind": "giveaway", "post_id": item["id"]}

        def send(client, **body):
            return client.post(url, {"content": "Hi", **body}, format="json")

        # The owner writes back about it, then so does the person who asked.
        for client in (self.ask, self.help):
            sent = send(client, community_post=ref)
            self.assertEqual(sent.status_code, 201, sent.data)
            tag = sent.data["community_post"]
            self.assertEqual((tag["post_id"], tag["title"]), (item["id"], "Desk lamp"))
            self.assertTrue(tag["photo_url"])
        # A reply quotes its message, not the post.
        reply = send(self.help, community_post=ref, reply_to=sent.data["id"])
        self.assertIsNone(reply.data["community_post"])
        self.assertIsNone(send(self.ask).data["community_post"])
        self.assertEqual(
            send(self.ask, community_post={"kind": "x", "post_id": "../x"}).status_code, 400
        )

        # Someone else's post isn't theirs to tag, and one that is gone
        # doesn't stop the message.
        theirs = self.look.post(
            HELP, {"title": "Private", "category": "other"}, format="json"
        ).data
        other = send(self.ask, community_post={"kind": "help", "post_id": theirs["id"]})
        self.assertEqual((other.status_code, other.data["community_post"]), (201, None))
        self.ask.delete(f"{GIVE}{item['id']}/")
        gone = send(self.ask, community_post=ref)
        self.assertEqual((gone.status_code, gone.data["community_post"]), (201, None))

    def test_an_offer_counts_even_when_they_take_no_messages(self):
        oid = self.request_help()["id"]
        res = self.offer(oid, message="Hi")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.ask.get(f"{HELP}{oid}/").data["response_count"], 1)
        with mock.patch("accounts.utils.can_message", return_value=False):
            res = self.ask.post(
                f"{HELP}{oid}/responders/{self.helper.id}/", {"action": "accept"},
                format="json",
            )
        self.assertEqual((res.status_code, res.data["status"]), (200, "in_progress"))
        self.assertIsNone(res.data["chat_id"])
        self.assertIn("does not accept", res.data["chat_error"])
        self.assertEqual(Message.objects.count(), 0)

    def test_changing_helper_and_closing_credits_the_right_one(self):
        oid = self.request_help()["id"]
        url = f"{HELP}{oid}/"
        self.offer(oid)
        self.offer(oid, self.look)
        for person in (self.helper, self.other):
            self.ask.post(f"{url}responders/{person.id}/", {"action": "accept"}, format="json")
        self.assertEqual(self.help.get(url).data["my_offer"], "pending")
        self.assertEqual(self.told(self.helper, "offer_help_closed"), 1)
        # Whoever is helping keeps it on their board; the rest don't.
        self.assertEqual(self.look.get(HELP, {"board": "true"}).data["count"], 1)
        self.assertEqual(self.help.get(HELP, {"board": "true"}).data["count"], 0)

        done = {"status": "completed", "helped_by": self.asker.id}
        self.assertEqual(self.ask.patch(url, done, format="json").status_code, 400)
        self.assertEqual(
            self.ask.patch(url, {"helped_by": self.helper.id}, format="json").status_code, 400
        )
        done["helped_by"] = self.helper.id
        for _ in range(2):
            res = self.ask.patch(url, done, format="json")
            self.assertEqual(res.data["accepted_helper_id"], self.helper.id)
        self.assertEqual(self.told(self.helper, "offer_help_completed"), 1)
        self.assertEqual(self.told(self.other, "offer_help_closed"), 1)

    def test_helper_marks_done_and_asker_confirms(self):
        oid = self.request_help()["id"]
        url = f"{HELP}{oid}/"
        self.offer(oid)
        # Not accepted yet: nothing to complete.
        self.assertEqual(self.help.post(f"{url}complete/").status_code, 403)
        self.ask.post(f"{url}responders/{self.helper.id}/", {"action": "accept"}, format="json")
        self.assertEqual(self.ask.post(f"{url}confirm/").status_code, 400)
        self.assertEqual(self.look.post(f"{url}complete/").status_code, 403)

        res = self.help.post(f"{url}complete/")
        self.assertEqual((res.status_code, res.data["status"]), (200, "in_progress"))
        self.assertTrue(res.data["awaiting_confirmation"])
        self.help.post(f"{url}complete/")
        self.assertEqual(self.told(self.asker, "offer_help_done"), 1)

        # "Not yet" sends it back to in progress.
        res = self.ask.post(f"{url}confirm/", {"helped": False}, format="json")
        self.assertFalse(res.data["awaiting_confirmation"])
        self.assertEqual(self.told(self.helper, "offer_help_not_done"), 1)

        self.help.post(f"{url}complete/")
        self.assertEqual(self.help.post(f"{url}confirm/").status_code, 403)
        res = self.ask.post(f"{url}confirm/")
        self.assertEqual((res.status_code, res.data["status"]), (200, "completed"))
        self.assertTrue(res.data["resolved_at"])
        self.assertEqual(self.told(self.helper, "offer_help_completed"), 1)
        self.assertEqual(self.help.post(f"{url}complete/").status_code, 400)

        again = self.request_help()["id"]
        self.offer(again)
        helpers = self.ask.get(f"{HELP}{again}/").data["helpers"]
        self.assertEqual(helpers[0]["completed_helps"], 1)

    def test_a_new_helper_starts_without_the_old_ones_done(self):
        oid = self.request_help()["id"]
        url = f"{HELP}{oid}/"
        self.offer(oid)
        self.offer(oid, self.look)
        self.ask.post(f"{url}responders/{self.helper.id}/", {"action": "accept"}, format="json")
        self.help.post(f"{url}complete/")
        res = self.ask.post(f"{url}responders/{self.other.id}/", {"action": "accept"}, format="json")
        self.assertFalse(res.data["awaiting_confirmation"])
        self.assertEqual(self.ask.post(f"{url}confirm/").status_code, 400)

    def test_old_action_names_still_work(self):
        oid = self.request_help(address="12 Lake Road")["id"]
        url = f"{HELP}{oid}/"
        self.offer(oid)
        res = self.ask.post(
            f"{url}address-access/", {"action": "approve", "user_id": self.helper.id},
            format="json",
        )
        self.assertTrue(res.data["helpers"][0]["address_shared"])
        res = self.ask.post(
            f"{url}responders/{self.helper.id}/", {"action": "reject"}, format="json"
        )
        self.assertEqual(res.data["helpers"], [])

    def test_closing_with_nobodys_help_credits_nobody(self):
        oid = self.request_help()["id"]
        url = f"{HELP}{oid}/"
        self.offer(oid)
        self.ask.post(f"{url}responders/{self.helper.id}/", {"action": "accept"}, format="json")
        done = {"status": "completed", "helped_by": ""}
        self.assertIsNone(self.ask.patch(url, done, format="json").data["accepted_helper_id"])
        self.assertEqual(self.told(self.helper, "offer_help_completed"), 0)

    def test_a_helper_can_back_out_but_not_after_being_declined(self):
        oid = self.request_help()["id"]
        url = f"{HELP}{oid}/"
        self.assertEqual(self.help.delete(f"{url}respond/").status_code, 400)
        self.offer(oid)
        decide = f"{url}responders/{self.helper.id}/"
        self.ask.post(decide, {"action": "accept"}, format="json")
        res = self.help.delete(f"{url}respond/")
        self.assertEqual((res.data["status"], res.data["my_offer"]), ("open", None))
        self.assertEqual(self.told(self.asker, "offer_help_withdrawn"), 1)
        self.offer(oid)
        self.ask.post(decide, {"action": "decline"}, format="json")
        self.assertEqual(self.offer(oid, message="Please").status_code, 400)
        self.assertEqual(Message.objects.count(), 0)

    def test_an_item_is_promised_then_given_to_someone(self):
        item = self.give(photo_1=photo()).data
        url = f"{GIVE}{item['id']}/"
        # A question starts a chat without asking for the item.
        res = self.help.post(f"{url}ask/", {"message": "Does it work?"}, format="json")
        self.assertTrue(res.data["chat_id"])
        self.assertFalse(self.help.get(url).data["has_entered"])
        self.assertEqual(self.help.post(f"{url}ask/").status_code, 400)
        self.assertEqual(
            self.ask.post(f"{url}ask/", {"message": "x"}, format="json").status_code, 400
        )

        res = self.help.post(f"{url}enter/", {"message": "I need it", **NEAR}, format="json")
        self.assertEqual((res.data["my_request"], res.data["entry_count"]), ("pending", 1))
        self.assertEqual(res.data["host_exi_id"], self.asker.exi_id)
        self.assertEqual(Message.objects.filter(community_post__kind="giveaway").count(), 2)
        # Asked for before requests were kept: known by id alone.
        path = f"{community.GIVEAWAYS_DIR}/{item['id']}.json"
        rec = community._read_json(path)
        rec["participants"].append(self.other.id)
        community._write_json(path, rec)
        asked = self.ask.get(url).data
        self.assertEqual(asked["request_count"], 2)
        self.assertEqual([r["name"] for r in asked["requesters"]], ["Helper", "Other"])
        self.assertEqual(asked["requesters"][0]["message"], "I need it")
        self.assertEqual(asked["requesters"][0]["distance_km"], 1.1)

        pick = f"{url}requesters/{self.helper.id}/"
        self.assertEqual(
            self.look.post(pick, {"action": "accept"}, format="json").status_code, 403
        )
        res = self.ask.post(pick, {"action": "accept"}, format="json")
        self.assertTrue(res.data["requesters"][0]["accepted"])
        self.assertEqual(self.told(self.helper, "giveaway_accepted"), 1)
        seen = self.look.get(url).data
        self.assertTrue(seen["is_reserved"])
        self.assertEqual((seen["status"], seen["my_request"]), ("active", "pending"))
        self.assertEqual(seen["participants"], [self.other.id])
        for private in ("requests", "accepted_user_id", "given_to", "position"):
            self.assertNotIn(private, seen)

        bad = {"status": "given", "given_to": self.asker.id}
        self.assertEqual(self.ask.patch(url, bad, format="json").status_code, 400)
        self.ask.patch(url, {"status": "given"}, format="json")
        self.assertEqual(community.get_giveaway(item["id"])["given_to"], self.helper.id)
        self.assertEqual(self.told(self.helper, "giveaway_given"), 1)
        self.assertEqual(self.told(self.other, "giveaway_closed"), 1)
        # Back on the board, it is nobody's.
        res = self.ask.patch(url, {"status": "active"}, format="json")
        self.assertFalse(res.data["is_reserved"])

    def test_taking_back_a_request_frees_the_item(self):
        item = self.give(photo_1=photo()).data
        url = f"{GIVE}{item['id']}/"
        self.help.post(f"{url}enter/")
        self.ask.post(
            f"{url}requesters/{self.helper.id}/", {"action": "accept"}, format="json"
        )
        res = self.help.delete(f"{url}enter/")
        self.assertEqual((res.data["my_request"], res.data["is_reserved"]), (None, False))
        self.assertFalse(res.data["has_entered"])
        self.assertEqual(self.told(self.asker, "giveaway_withdrawn"), 1)

    def titles(self, url, **params):
        res = self.help.get(url, params)
        self.assertEqual(res.status_code, 200, res.data)
        return {p["title"] for p in res.data.get("offers", res.data.get("giveaways"))}

    def test_requests_can_be_filtered_by_several_things_at_once(self):
        self.request_help(title="petrol")
        self.request_help(title="pills", category="medical", urgency="today")
        self.request_help(title="stage", category="other", category_label="Event help",
                          urgency="")
        both = {"petrol", "pills"}
        self.assertEqual(self.titles(HELP, category="fuel_bike"), {"petrol"})
        self.assertEqual(self.titles(HELP, category="fuel_bike, Medical"), both)
        self.assertEqual(self.titles(HELP, category=["fuel_bike", "medical"]), both)
        self.assertEqual(
            self.titles(HELP, category="medical", category_label="event HELP"),
            {"pills", "stage"},
        )
        self.assertEqual(self.titles(HELP, urgency="now,today"), both)
        # Not saying how soon counts as whenever.
        self.assertEqual(self.titles(HELP, urgency="flexible"), {"stage"})
        # Different kinds of filter narrow together.
        self.assertEqual(self.titles(HELP, category="fuel_bike", urgency="today"), set())

    def test_giveaways_can_be_filtered_by_condition_and_status(self):
        self.give(photo_1=photo(), title="lamp")
        book = self.give(photo_1=photo(), title="book", category="books",
                         condition="Used \u2013 Good").data
        items = {"kind": "item"}
        self.assertEqual(
            self.titles(GIVE, **items, condition="used \u2013 good"), {"book"}
        )
        self.assertEqual(
            self.titles(GIVE, **items, condition=["Like New", "Used \u2013 Good"]),
            {"lamp", "book"},
        )
        self.ask.patch(f"{GIVE}{book['id']}/", {"status": "given"}, format="json")
        self.assertEqual(self.titles(GIVE, **items, status="active"), {"lamp"})
        self.assertEqual(self.titles(GIVE, **items, category="books,home"), {"lamp", "book"})

    def test_the_radius_keeps_your_own_and_unplaced_posts(self):
        self.request_help(title="near")
        self.request_help(title="far", lat=14.2)
        self.ask.post(HELP, {"title": "unplaced"}, format="json")
        self.help.post(HELP, {"title": "mine", "lat": 20, "lng": 79}, format="json")
        shown = {"near", "unplaced", "mine"}
        self.assertEqual(self.titles(HELP, **NEAR, radius_km=5), shown)
        # Without a usable radius or position there is nothing to measure.
        everything = shown | {"far"}
        for params in ({"radius_km": 5}, {**NEAR, "radius_km": "nan"},
                       {**NEAR, "radius_km": "-1"}, NEAR):
            self.assertEqual(self.titles(HELP, **params), everything)

    def test_filters_reach_past_the_newest_posts(self):
        self.request_help(title="old near")
        for i in range(2):
            self.request_help(title=f"new far {i}", lat=20)
        with mock.patch.object(community, "BOARD_LIMIT", 2):
            board = {"board": "true", **NEAR}
            self.assertNotIn("old near", self.titles(HELP, **board))
            self.assertTrue(self.help.get(HELP, board).data["has_more"])
            found = self.help.get(HELP, {**board, "radius_km": 5}).data
            self.assertEqual([o["title"] for o in found["offers"]], ["old near"])
            self.assertFalse(found["has_more"])

    def test_raffles_are_unchanged_and_off_the_board(self):
        self.assertEqual(
            self.ask.post(GIVE, {"title": "Draw"}, format="json").status_code, 400
        )
        raffle = self.ask.post(GIVE, {"title": "Draw", "prize": "Mug"}, format="json").data
        self.assertEqual(self.help.get(GIVE, {"kind": "item"}).data["count"], 0)
        url = f"{GIVE}{raffle['id']}/"
        self.help.post(f"{url}enter/")
        self.assertEqual(self.ask.post(f"{url}draw/").data["winners"], [self.helper.id])


def befriend(a, b):
    """[a] and [b] save each other's numbers: friends both ways."""
    from accounts.user_preferences import get_section_preferences, update_section_preferences

    for me, them in ((a, b), (b, a)):
        prefs = get_section_preferences(me.id, "contacts") or {}
        prefs.setdefault("contact_list", []).append({
            "first_name": them.display_name,
            "phone_number": them.phone,
            "matched_user_id": them.id,
            "addition_method": "phone",
        })
        update_section_preferences(me.id, "contacts", prefs)


@override_settings(SECURE_SSL_REDIRECT=False)
class HelpAudienceReachAddressTests(APITestCase):
    """Who sees a request, how far it reaches, and the address kept private
    until the person who asked shares it."""

    # The boards' fixtures, without running their tests a second time.
    setUp = CommunityTests.setUp
    person = CommunityTests.person
    request_help = CommunityTests.request_help

    def board(self, client, **params):
        res = client.get(HELP, {"board": "true", **params})
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["offers"]

    def test_friends_only_reaches_friends(self):
        befriend(self.asker, self.helper)
        oid = self.request_help(audience="friends")["id"]
        self.assertEqual([o["id"] for o in self.board(self.help, **NEAR)], [oid])
        self.assertEqual(self.board(self.look, **NEAR), [])
        self.assertEqual(self.look.get(f"{HELP}{oid}/", NEAR).status_code, 404)
        res = self.look.post(f"{HELP}{oid}/respond/", NEAR, format="json")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(self.board(self.ask)[0]["audience"], "friends")

    def test_friends_of_friends_reach_one_step_further(self):
        befriend(self.asker, self.helper)
        befriend(self.helper, self.other)
        _, stranger = self.person("Stranger", "+919876500009")
        self.request_help(audience="friends_of_friends")
        self.assertEqual(len(self.board(self.help, **NEAR)), 1)
        self.assertEqual(len(self.board(self.look, **NEAR)), 1)
        self.assertEqual(self.board(stranger, **NEAR), [])

    def test_an_unknown_audience_is_everyone(self):
        self.assertEqual(self.request_help(audience="aliens")["audience"], "everyone")
        self.assertEqual(len(self.board(self.look, **NEAR)), 1)

    def test_a_reach_keeps_it_to_people_that_close(self):
        oid = self.request_help(reach_km="1")["id"]
        self.assertEqual(self.board(self.help, **NEAR), [])  # 1.1 km away
        self.assertEqual(len(self.board(self.help, **HERE)), 1)
        # Where they are isn't known: the poster asked to keep it close.
        self.assertEqual(self.board(self.help), [])
        self.assertEqual(len(self.board(self.ask)), 1)
        # Once they've offered, they keep seeing it wherever they go.
        self.help.post(f"{HELP}{oid}/respond/", HERE, format="json")
        self.assertEqual(len(self.board(self.help, lat=20, lng=79)), 1)
        self.assertEqual(self.request_help(reach_km="5000")["reach_km"], community.MAX_REACH_KM)
        self.assertIsNone(self.request_help(reach_km="")["reach_km"])

    def test_a_giveaway_has_an_audience_and_reach_too(self):
        befriend(self.asker, self.helper)
        res = CommunityTests.give(self, photo_1=photo(), audience="friends", reach_km="5")
        self.assertEqual(res.status_code, 201, res.data)
        gid = res.data["id"]
        self.assertEqual((res.data["audience"], res.data["reach_km"]), ("friends", 5.0))
        items = lambda c: [g["id"] for g in c.get(GIVE, {"kind": "item", **NEAR}).data["giveaways"]]
        self.assertEqual(items(self.help), [gid])
        self.assertEqual(items(self.look), [])
        self.assertEqual(self.look.get(f"{GIVE}{gid}/", NEAR).status_code, 404)
        self.assertEqual(
            self.look.post(f"{GIVE}{gid}/enter/", NEAR, format="json").status_code, 404
        )
        res = self.ask.patch(f"{GIVE}{gid}/", {"audience": "everyone", "reach_km": ""}, format="multipart")
        self.assertEqual((res.data["audience"], res.data["reach_km"]), ("everyone", None))
        self.assertEqual(items(self.look), [gid])

    def test_the_circle_filter_keeps_posts_by_people_you_know(self):
        befriend(self.asker, self.helper)
        befriend(self.helper, self.other)
        oid = self.request_help()["id"]
        self.assertEqual(len(self.board(self.look, **NEAR)), 1)
        self.assertEqual(self.board(self.look, circle="friends", **NEAR), [])
        self.assertEqual(
            [o["id"] for o in self.board(self.look, circle="friends_of_friends", **NEAR)], [oid]
        )
        self.assertEqual(len(self.board(self.help, circle="friends", **NEAR)), 1)
        self.assertEqual(len(self.board(self.look, circle="everyone", **NEAR)), 1)
        # Each post says how close its poster is, for the app's own filtering.
        self.assertEqual(self.board(self.look, **NEAR)[0]["owner_circle"], "friends_of_friends")
        self.assertEqual(self.board(self.help, **NEAR)[0]["owner_circle"], "friends")
        self.assertEqual(self.board(self.ask)[0]["owner_circle"], "self")
        # Your own posts are always yours to see.
        self.assertEqual(len(self.board(self.ask, circle="friends")), 1)

    def test_the_address_waits_for_the_poster_to_share_it(self):
        address = "Flat 4B, Lake View Apartments\n12th Cross, Near Gandhi Park, " + "x" * 300
        oid = self.request_help(address=address, location="Near Gandhi Park")["id"]
        url = f"{HELP}{oid}/"
        mine = self.ask.get(url).data
        self.assertEqual(mine["address"], address[: community.MAX_ADDRESS])
        self.assertEqual(mine["address_state"], "shared")

        seen = self.board(self.help, **NEAR)[0]
        self.assertEqual((seen["address"], seen["address_state"]), ("", "locked"))
        self.assertEqual(seen["location"], "Near Gandhi Park")
        self.assertNotIn("Lake View", str(seen))
        self.assertNotIn("address_shared_with", seen)
        # Strangers get the distance to the kilometre, not to the door.
        self.assertEqual(seen["distance_km"], 1.0)

        ask_for_it = {"action": "request"}
        res = self.help.post(f"{url}address/", ask_for_it, format="json")
        self.assertEqual(res.status_code, 400)  # offer to help first
        self.help.post(f"{url}respond/", NEAR, format="json")
        res = self.help.post(f"{url}address/", ask_for_it, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["address_state"], "requested")
        self.assertEqual(res.data["address"], "")
        self.assertTrue(Notification.objects.filter(
            recipient=self.asker, data__type="offer_help_address_request",
        ).exists())

        owner = self.ask.get(url).data
        self.assertEqual(owner["address_request_count"], 1)
        self.assertTrue(owner["helpers"][0]["wants_address"])
        self.assertFalse(owner["helpers"][0]["address_shared"])

        # Only the poster decides, and only for someone who offered.
        share = {"action": "share", "user_id": self.helper.id}
        self.assertEqual(self.help.post(f"{url}address/", share, format="json").status_code, 403)
        res = self.ask.post(f"{url}address/", {**share, "user_id": self.other.id}, format="json")
        self.assertEqual(res.status_code, 404)
        res = self.ask.post(f"{url}address/", share, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data["helpers"][0]["address_shared"])

        shared = self.help.get(url, NEAR).data
        self.assertEqual((shared["address_state"], shared["address"]), ("shared", mine["address"]))
        self.assertEqual(shared["distance_km"], 1.1)
        self.assertNotIn("Lake View", str(self.look.get(url, NEAR).data))

        self.ask.post(f"{url}address/", {"action": "revoke", "user_id": self.helper.id}, format="json")
        self.assertEqual(self.help.get(url, NEAR).data["address_state"], "locked")

    def test_a_new_address_has_to_be_shared_again(self):
        oid = self.request_help(address="Old house")["id"]
        url = f"{HELP}{oid}/"
        self.help.post(f"{url}respond/", NEAR, format="json")
        self.ask.post(f"{url}address/", {"action": "share", "user_id": self.helper.id}, format="json")
        self.assertEqual(self.help.get(url).data["address"], "Old house")
        self.ask.patch(url, {"address": "New house"}, format="json")
        self.assertEqual(self.help.get(url).data["address_state"], "locked")

    def test_backing_out_or_being_declined_drops_the_address(self):
        oid = self.request_help(address="Home")["id"]
        url = f"{HELP}{oid}/"
        self.help.post(f"{url}respond/", NEAR, format="json")
        self.ask.post(f"{url}address/", {"action": "share", "user_id": self.helper.id}, format="json")
        self.ask.post(f"{url}responders/{self.helper.id}/", {"action": "decline"}, format="json")
        self.assertNotIn(self.helper.id, community.get_help_offer(oid)["address_shared_with"])

    def test_no_address_no_asking(self):
        oid = self.request_help()["id"]
        self.help.post(f"{HELP}{oid}/respond/", NEAR, format="json")
        res = self.help.post(f"{HELP}{oid}/address/", {"action": "request"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.board(self.help, **NEAR)[0]["address_state"], "none")
