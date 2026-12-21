from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import BlockedUser, BusinessEndorsement
from chats.models import Conversation, ConversationParticipant

User = get_user_model()


class KnownRecommendersTestCase(APITestCase):
    """``known_recommenders`` on ``GET business/<ident>/public/``: the people
    the viewer knows who recommend the business, never the viewer."""

    def setUp(self):
        self.viewer = self._user("viewer")
        self.biz = self._user("ganga", is_business=True, business_name="Ganga Enterprise")
        self.friends = [self._user(f"friend{i}") for i in range(5)]
        self.stranger = self._user("stranger")
        for f in self.friends:
            self._chat(self.viewer, f)

    def _user(self, name, **extra):
        return User.objects.create_user(
            username=name,
            email=f"{name}@example.com",
            password="Password123!",
            display_name=name.title(),
            exi_id=f"EXI-{name.upper()}",
            **extra,
        )

    def _chat(self, a, b):
        c = Conversation.objects.create(type="direct")
        ConversationParticipant.objects.create(conversation=c, user=a)
        ConversationParticipant.objects.create(conversation=c, user=b)

    def _get(self, as_user=None):
        if as_user is None:
            self.client.credentials()
        else:
            token = RefreshToken.for_user(as_user).access_token
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        res = self.client.get(f"/api/business/{self.biz.exi_id}/public/", secure=True)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def test_counts_people_you_know_and_shows_three(self):
        for f in self.friends[:4]:
            BusinessEndorsement.objects.create(recommender=f, business=self.biz, rating=5)
        BusinessEndorsement.objects.create(recommender=self.stranger, business=self.biz)
        # A 2★ "recommendation" is private feedback, not social proof.
        BusinessEndorsement.objects.create(recommender=self.friends[4], business=self.biz, rating=2)

        known = self._get(self.viewer)["known_recommenders"]
        self.assertEqual(known["count"], 4)
        self.assertFalse(known["you_recommend"])
        self.assertEqual(len(known["recommenders"]), 3)
        ids = {r["user_id"] for r in known["recommenders"]}
        self.assertTrue(ids <= {f.id for f in self.friends[:4]})
        # Everyone public counts toward the total, the viewer's circle or not.
        self.assertEqual(self._get(self.viewer)["recommendation_count"], 5)

    def test_never_counts_you_but_says_you_recommend(self):
        BusinessEndorsement.objects.create(recommender=self.viewer, business=self.biz)
        BusinessEndorsement.objects.create(recommender=self.friends[0], business=self.biz)
        known = self._get(self.viewer)["known_recommenders"]
        self.assertEqual(known["count"], 1)
        self.assertTrue(known["you_recommend"])

    def test_blocked_people_are_left_out(self):
        BusinessEndorsement.objects.create(recommender=self.friends[0], business=self.biz)
        BlockedUser.objects.create(blocker=self.viewer, blocked=self.friends[0])
        self.assertEqual(self._get(self.viewer)["known_recommenders"]["count"], 0)

    def test_signed_out_and_owner_get_nothing(self):
        BusinessEndorsement.objects.create(recommender=self.friends[0], business=self.biz)
        self.assertIsNone(self._get()["known_recommenders"])
        self.assertIsNone(self._get(self.biz)["known_recommenders"])

    def test_chat_profile_card_carries_them(self):
        """The card opened from the chat with the business, not only its
        public page, says who you know recommends it."""
        BusinessEndorsement.objects.create(recommender=self.friends[0], business=self.biz)
        c = Conversation.objects.create(type="direct")
        ConversationParticipant.objects.create(conversation=c, user=self.viewer)
        ConversationParticipant.objects.create(conversation=c, user=self.biz)
        token = RefreshToken.for_user(self.viewer).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        res = self.client.get(f"/api/chats/{c.id}/profile-card/", secure=True)
        self.assertEqual(res.status_code, 200, res.content)
        business = res.json()["business"]
        self.assertIsNotNone(business)
        known = business["known_recommenders"]
        self.assertEqual(known["count"], 1)
        self.assertEqual(known["recommenders"][0]["user_id"], self.friends[0].id)
