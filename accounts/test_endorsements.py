from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import BlockedUser, BusinessEndorsement
from accounts.user_preferences import get_section_preferences, update_section_preferences
from chats.models import Conversation, ConversationParticipant

User = get_user_model()

FEED = "/api/discovery/friend-recommendations/"


def _user(name, phone, **extra):
    return User.objects.create_user(
        username=name,
        email=f"{name}@example.com",
        password="Password123!",
        display_name=name.title(),
        phone=phone,
        **extra,
    )


def _save(owner, *people):
    update_section_preferences(
        owner.id,
        "contacts",
        {"contact_list": [{"name": f"My {p.username}", "phone_number": p.phone} for p in people]},
    )


def _chat(a, b):
    conv = Conversation.objects.create(type="direct")
    ConversationParticipant.objects.create(conversation=conv, user=a)
    ConversationParticipant.objects.create(conversation=conv, user=b)
    return conv


@override_settings(SECURE_SSL_REDIRECT=False)
class EndorsementTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.viewer = _user("viewer", "+919000000001")
        self.friend = _user("friend", "+919000000002")
        self.stranger = _user("stranger", "+919000000003")
        self.cafe = _user("cafe", "+919000000010", is_business=True, business_name="Urban Brew")
        update_section_preferences(self.cafe.id, "business", {"categories": ["Cafe"], "city": "Pune"})
        # Viewer and friend have each other saved.
        _save(self.viewer, self.friend, self.stranger)
        _save(self.friend, self.viewer)

    def _endorse(self, who, biz, **body):
        self.client.force_authenticate(who)
        return self.client.put(f"/api/business/{biz.exi_id}/endorsement/", body, format="json")

    def _feed(self):
        self.client.force_authenticate(self.viewer)
        res = self.client.get(FEED)
        self.assertEqual(res.status_code, 200)
        return res.data["results"]

    # -- own endorsement ----------------------------------------------------

    def test_put_is_idempotent_and_counts_once(self):
        # Preferences live outside the test database, so compare to before.
        def count():
            return get_section_preferences(self.cafe.id, "business").get("recommendation_count", 0)

        before = count()
        self.assertEqual(self._endorse(self.friend, self.cafe, rating=5).status_code, 201)
        res = self._endorse(self.friend, self.cafe, rating=4, tags=["Great coffee"], note=" Lovely ")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["note"], "Lovely")
        self.assertEqual(BusinessEndorsement.objects.count(), 1)
        self.assertEqual(count(), before + 1)

        self.client.force_authenticate(self.friend)
        self.assertEqual(self.client.delete(f"/api/business/{self.cafe.exi_id}/endorsement/").status_code, 204)
        self.assertEqual(BusinessEndorsement.objects.count(), 0)
        self.assertEqual(count(), before)

    def test_rejects_bad_input_and_self_endorsement(self):
        self.assertEqual(self._endorse(self.friend, self.cafe, rating=9).status_code, 400)
        self.assertEqual(self._endorse(self.friend, self.cafe, tags=["a", "b", "c", "d"]).status_code, 400)
        self.assertEqual(self._endorse(self.cafe, self.cafe).status_code, 400)
        self.assertEqual(self._endorse(self.friend, self.viewer).status_code, 404)

    def test_mine_lists_my_endorsements(self):
        self._endorse(self.friend, self.cafe, rating=5)
        self.client.force_authenticate(self.friend)
        res = self.client.get("/api/business/endorsements/mine/")
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["business_exi_id"], self.cafe.exi_id)

    # -- feed ---------------------------------------------------------------

    def test_mutual_contact_recommendation_shows_with_saved_name(self):
        self._endorse(self.friend, self.cafe, rating=5, note="Best cold brew")
        [card] = self._feed()
        self.assertEqual(card["business"]["name"], "Urban Brew")
        self.assertEqual(card["recommenders"][0]["name"], "My friend")
        self.assertEqual(card["recommenders"][0]["note"], "Best cold brew")
        self.assertEqual(card["media"]["kind"], "none")

    def test_one_sided_contact_is_not_shown(self):
        # Viewer saved the stranger; the stranger never saved the viewer.
        self._endorse(self.stranger, self.cafe, rating=5)
        self.assertEqual(self._feed(), [])

    def test_direct_chat_counts_as_knowing(self):
        other = _user("chatty", "+919000000004")
        _chat(self.viewer, other)
        self._endorse(other, self.cafe)
        [card] = self._feed()
        self.assertEqual(card["recommenders"][0]["name"], "Chatty")

    def test_chat_partner_who_runs_a_business_still_counts(self):
        owner = _user("owner", "+919000000006", is_business=True, business_name="Owner Co")
        _chat(self.viewer, owner)
        self._endorse(owner, self.cafe, rating=5)
        [card] = self._feed()
        self.assertEqual(card["business"]["name"], "Urban Brew")

    def test_low_ratings_blocks_and_own_recommendations_are_hidden(self):
        self._endorse(self.friend, self.cafe, rating=2)
        self.assertEqual(self._feed(), [])

        self._endorse(self.friend, self.cafe, rating=5)
        BlockedUser.objects.create(blocker=self.viewer, blocked=self.friend)
        self.assertEqual(self._feed(), [])
        BlockedUser.objects.all().delete()

        self._endorse(self.viewer, self.cafe)
        self.assertEqual(self._feed(), [])

    def test_stale_recommendations_drop_out(self):
        self._endorse(self.friend, self.cafe, rating=5)
        BusinessEndorsement.objects.update(updated_at=timezone.now() - timedelta(days=120))
        self.assertEqual(self._feed(), [])

    def test_product_photo_then_logo_and_best_offer(self):
        update_section_preferences(
            self.cafe.id,
            "business",
            {
                "products": [
                    {"id": "p0", "name": "Sold out", "image_url": "https://x/0.jpg", "is_available": False},
                    {"id": "p1", "name": "Cold brew", "image_url": "https://x/1.jpg", "price": "180"},
                ],
                "offers": [
                    {"id": "o1", "title": "Small", "discount_percent": 5},
                    {"id": "o2", "title": "Big", "discount_percent": 10},
                    {"id": "o3", "title": "Gone", "discount_percent": 50, "expires_at": "2000-01-01T00:00:00Z"},
                ],
            },
        )
        self._endorse(self.friend, self.cafe, rating=5)
        [card] = self._feed()
        self.assertEqual(card["media"]["kind"], "product")
        self.assertEqual(card["media"]["url"], "https://x/1.jpg")
        self.assertEqual(card["offer"]["label"], "10% off")

        update_section_preferences(self.cafe.id, "business", {"products": [], "logo_path": "logos/cafe.png"})
        [card] = self._feed()
        self.assertEqual(card["media"]["kind"], "logo")

    def test_more_friends_rank_higher_and_group_into_one_card(self):
        bakery = _user("bakery", "+919000000011", is_business=True, business_name="Crumbs")
        pal = _user("pal", "+919000000005")
        _chat(self.viewer, pal)
        self._endorse(self.friend, bakery, rating=4)
        self._endorse(self.friend, self.cafe, rating=4)
        self._endorse(pal, self.cafe, rating=4)
        cards = self._feed()
        self.assertEqual([c["business"]["name"] for c in cards], ["Urban Brew", "Crumbs"])
        self.assertEqual(cards[0]["recommender_count"], 2)
        self.assertEqual(cards[0]["average_rating"], 4.0)


@override_settings(SECURE_SSL_REDIRECT=False)
class BusinessNotificationTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.fan = _user("fan", "+919000000020")
        self.shop = _user("shop", "+919000000021", is_business=True, business_name="Foodzar")
        self.client.force_authenticate(self.fan)

    def _put(self, **body):
        return self.client.put(f"/api/business/{self.shop.exi_id}/endorsement/", body, format="json")

    def _notes(self):
        from chats.models import Notification

        return list(Notification.objects.filter(recipient=self.shop, data__type="business_recommendation"))

    def test_new_recommendation_notifies_with_reply_target(self):
        conv = _chat(self.fan, self.shop)
        self._put(rating=5, note="Great food")
        [n] = self._notes()
        self.assertEqual(n.sender, self.fan)
        self.assertEqual(n.title, "Fan recommended Foodzar")
        self.assertIn("“Great food”", n.body)
        self.assertEqual(n.data["recommender_exi_id"], self.fan.exi_id)
        self.assertEqual(n.data["chat_id"], str(conv.id))

    def test_low_rating_still_notifies(self):
        self._put(rating=2, note="Cold food")
        [n] = self._notes()
        self.assertEqual(n.title, "Fan left Foodzar a 2★ review")

    def test_unchanged_save_sends_nothing_and_quick_edits_coalesce(self):
        self._put(rating=4)
        self._put(rating=4)
        self.assertEqual(len(self._notes()), 1)
        self._put(rating=5, note="Even better")
        [n] = self._notes()
        self.assertEqual(n.title, "Fan updated their review of Foodzar")
        self.assertIn("Even better", n.body)

    def test_blocked_business_hears_nothing(self):
        BlockedUser.objects.create(blocker=self.shop, blocked=self.fan)
        self._put(rating=5)
        self.assertEqual(self._notes(), [])
