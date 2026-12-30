"""How long a recommendation shows on friends' home feeds: 3, 6 or 24 hours."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import BusinessEndorsement
from chats.models import Conversation, ConversationParticipant

User = get_user_model()
FEED = "/api/discovery/friend-recommendations/"


class EndorsementWindowTests(APITestCase):
    def setUp(self):
        self.me = self._user("me")
        self.friend = self._user("friend")
        self.biz = self._user("ganga", is_business=True, business_name="Ganga Enterprise")
        c = Conversation.objects.create(type="direct")
        ConversationParticipant.objects.create(conversation=c, user=self.me)
        ConversationParticipant.objects.create(conversation=c, user=self.friend)

    def _user(self, name, **extra):
        return User.objects.create_user(
            username=name, email=f"{name}@example.com", password="Password123!",
            display_name=name.title(), exi_id=f"EXI-{name.upper()}", **extra,
        )

    def _as(self, user):
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _recommend(self, **body):
        self._as(self.me)
        return self.client.put(
            f"/api/business/{self.biz.exi_id}/endorsement/",
            {"rating": 5, "tags": [], **body}, format="json", secure=True,
        )

    def _friend_feed(self):
        self._as(self.friend)
        res = self.client.get(FEED, secure=True)
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        return body.get("results", body) if isinstance(body, dict) else body

    def test_the_recommender_picks_how_long_and_a_day_is_the_default(self):
        res = self._recommend(duration_hours=6)
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["duration_hours"], 6)
        e = BusinessEndorsement.objects.get()
        left = e.feed_until - timezone.now()
        self.assertTrue(timedelta(hours=5, minutes=59) < left <= timedelta(hours=6))

        e.delete()
        self.assertEqual(self._recommend().json()["duration_hours"], 24)

    def test_other_lengths_are_refused(self):
        for bad in (1, 12, "abc", -3):
            self.assertEqual(self._recommend(duration_hours=bad).status_code, 400)
        self.assertFalse(BusinessEndorsement.objects.exists())

    def test_it_leaves_the_feed_when_its_time_is_up_but_still_counts(self):
        self._recommend(duration_hours=3)
        self.assertEqual(len(self._friend_feed()), 1)
        later = timezone.now() + timedelta(hours=3, minutes=1)
        with mock.patch("django.utils.timezone.now", return_value=later):
            self.assertEqual(self._friend_feed(), [])
        self.assertTrue(BusinessEndorsement.objects.filter(business=self.biz).exists())

    def test_saving_the_same_review_keeps_the_clock_and_news_restarts_it(self):
        self._recommend(duration_hours=3, note="Great")
        first = BusinessEndorsement.objects.get().feed_until
        self._recommend(note="Great")  # same review, length kept
        e = BusinessEndorsement.objects.get()
        self.assertEqual((e.feed_until, e.duration_hours), (first, 3))
        self._recommend(note="Even better now")
        self.assertGreater(BusinessEndorsement.objects.get().feed_until, first)

    def test_older_recommendations_without_a_window_still_show(self):
        BusinessEndorsement.objects.create(recommender=self.me, business=self.biz, rating=5)
        self.assertEqual(len(self._friend_feed()), 1)

    def _mine(self):
        self._as(self.me)
        res = self.client.get("/api/business/endorsements/mine/", secure=True)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()["results"]

    def test_your_own_card_matches_what_friends_see_and_ends_with_it(self):
        self._recommend(duration_hours=3)
        mine = self._mine()[0]["card"]
        theirs = self._friend_feed()[0]
        for part in ("business", "media", "offer"):
            self.assertEqual(mine[part], theirs[part])
        later = timezone.now() + timedelta(hours=3, minutes=1)
        with mock.patch("django.utils.timezone.now", return_value=later):
            row = self._mine()[0]
        self.assertIsNone(row["card"])
        self.assertEqual(row["business_exi_id"], self.biz.exi_id)

    def test_a_private_review_has_no_card(self):
        self._recommend(rating=2)
        self.assertIsNone(self._mine()[0]["card"])
