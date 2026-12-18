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
from chats.models import Notification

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
        self.assertEqual(offer["distance_km"], 1.1)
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

    def test_raffles_are_unchanged_and_off_the_board(self):
        self.assertEqual(
            self.ask.post(GIVE, {"title": "Draw"}, format="json").status_code, 400
        )
        raffle = self.ask.post(GIVE, {"title": "Draw", "prize": "Mug"}, format="json").data
        self.assertEqual(self.help.get(GIVE, {"kind": "item"}).data["count"], 0)
        url = f"{GIVE}{raffle['id']}/"
        self.help.post(f"{url}enter/")
        self.assertEqual(self.ask.post(f"{url}draw/").data["winners"], [self.helper.id])
