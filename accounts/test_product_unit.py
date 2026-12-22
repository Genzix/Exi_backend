"""A catalogue price can say what it is for: ₹2,500 per kg, per cft, per permit."""
from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.views import _product_unit

User = get_user_model()
PRODUCTS = "/api/business/products/"


class ProductUnitTests(APITestCase):
    def setUp(self):
        self.biz = User.objects.create_user(
            username="ganga", email="g@example.com", password="Password123!",
            is_business=True, business_name="Ganga", exi_id="EXI-GANGA",
        )
        token = RefreshToken.for_user(self.biz).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_unit_is_kept_and_edited(self):
        res = self.client.post(
            PRODUCTS, {"name": "Sand", "price": "2500", "unit": "per  cft"},
            format="json", secure=True,
        )
        self.assertEqual(res.status_code, 201, res.content)
        product = res.json().get("product", res.json())
        self.assertEqual(product["unit"], "cft")
        res = self.client.patch(
            f"{PRODUCTS}{product['id']}/", {"unit": "Permit"}, format="json", secure=True,
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json().get("product", res.json())["unit"], "Permit")

    def test_cleaning(self):
        self.assertEqual(_product_unit("/ litre"), "litre")
        self.assertEqual(_product_unit("PER kg"), "kg")
        self.assertEqual(_product_unit("permit"), "permit")
        self.assertEqual(_product_unit(None), "")
        self.assertEqual(len(_product_unit("x" * 99)), 20)
