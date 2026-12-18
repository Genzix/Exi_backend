from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

User = get_user_model()


@override_settings(SECURE_SSL_REDIRECT=False)
class ContactEditTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.me = User.objects.create_user(username="me", email="me@example.com", phone="+919000000001")
        self.asha = User.objects.create_user(username="asha", email="asha@example.com", phone="+919000000002")
        self.ravi = User.objects.create_user(username="ravi", email="ravi@example.com", phone="+919000000003")
        self.client.force_authenticate(self.me)
        res = self.client.post(
            "/api/contacts/", {"first_name": "Asha", "phone_number": self.asha.phone}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.url = f"/api/contacts/{res.data['id']}/"

    def patch(self, **data):
        return self.client.patch(self.url, data, format="json")

    def test_rename_keeps_the_person(self):
        res = self.patch(first_name="Ammu", last_name="", phone_number=self.asha.phone)
        self.assertEqual(res.data["contact"]["name"], "Ammu")
        self.assertEqual(res.data["contact"]["exi_id"], self.asha.exi_id)

    def test_new_number_is_matched_again(self):
        res = self.patch(phone_number=self.ravi.phone)
        self.assertEqual(res.data["contact"]["exi_id"], self.ravi.exi_id)

    def test_number_not_on_exi_drops_the_match(self):
        res = self.patch(phone_number="+919000000009")
        self.assertFalse(res.data["contact"]["is_registered"])

    def test_own_number_is_refused(self):
        self.assertEqual(self.patch(phone_number=self.me.phone).status_code, 400)
        self.assertEqual(self.client.get(self.url).data["phone_number"], self.asha.phone)
