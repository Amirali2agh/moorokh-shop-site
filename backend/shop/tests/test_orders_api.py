from decimal import Decimal

from django.test import TestCase

from shop.models import Cart, CartItem, Order, OrderItem, Product, ProductVariant


def make_variant(slug="order-fixture", *, price="1500.00", currency="IRR", stock=10, active=True, approved=True):
    product = Product.objects.create(
        slug=slug,
        name=f"Order fixture {slug}",
        is_active=active,
        is_approved=approved,
    )
    return ProductVariant.objects.create(
        product=product,
        sku=f"SKU-{slug.upper()}",
        price_amount=Decimal(price) if price is not None else None,
        currency_code=currency if price is not None else "",
        stock_on_hand=stock,
        is_active=True,
    )


CUSTOMER = {
    "name": "سارا محمدی",
    "phone": "09121234567",
    "city": "تهران",
    "address": "خیابان ولیعصر، پلاک ۱۲، واحد ۳",
    "note": "بعد از ۵ عصر تماس بگیرید.",
}


class OrderApiTests(TestCase):
    def setUp(self):
        self.variant = make_variant()
        self.client.post(
            "/api/cart/items/", {"product": "order-fixture", "quantity": 2}, content_type="application/json"
        )

    def checkout(self, customer=None, **extra):
        return self.client.post(
            "/api/orders/",
            {"customer": CUSTOMER if customer is None else customer, **extra},
            content_type="application/json",
        )

    def test_order_is_created_from_the_cart_with_a_snapshot(self):
        response = self.checkout()

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertRegex(payload["code"], r"^SG[2-9A-HJ-NP-Z]{8}$")
        self.assertEqual(payload["status"], "submitted")
        self.assertEqual(payload["payment_status"], "unpaid")
        self.assertEqual(payload["subtotal"], "3000.00")
        self.assertEqual(payload["currency_code"], "IRR")
        self.assertEqual(len(payload["lines"]), 1)
        self.assertEqual(payload["lines"][0]["quantity"], 2)
        self.assertEqual(payload["lines"][0]["unit_price"], "1500.00")
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(OrderItem.objects.count(), 1)

    def test_checkout_empties_the_cart_and_reserves_stock(self):
        self.checkout()

        self.assertEqual(CartItem.objects.count(), 0)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.reserved_quantity, 2)
        self.assertEqual(self.variant.available_quantity, 8)

    def test_catalog_availability_respects_reservations(self):
        self.variant.stock_on_hand = 2
        self.variant.save(update_fields=("stock_on_hand",))
        self.checkout()

        listed = self.client.get("/api/products").json()["results"]
        self.assertFalse(listed[0]["variants"][0]["is_available"])

    def test_order_price_snapshot_survives_a_later_price_change(self):
        self.checkout()
        self.variant.price_amount = Decimal("9999.00")
        self.variant.save(update_fields=("price_amount",))

        order = Order.objects.get()
        item = order.items.get()
        self.assertEqual(item.unit_price, Decimal("1500.00"))
        self.assertEqual(order.subtotal, Decimal("3000.00"))

    def test_empty_cart_is_rejected(self):
        self.client.delete("/api/cart/")

        response = self.checkout()

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Cart is empty.")
        self.assertEqual(Order.objects.count(), 0)

    def test_unpriced_lines_produce_an_inquiry_order_instead_of_a_total(self):
        make_variant("no-price", price=None)
        self.client.delete("/api/cart/")
        self.client.post(
            "/api/cart/items/", {"product": "no-price", "quantity": 1}, content_type="application/json"
        )

        response = self.checkout()

        self.assertEqual(response.status_code, 201)
        self.assertIsNone(response.json()["subtotal"])
        self.assertTrue(response.json()["has_unpriced_lines"])
        self.assertIsNone(response.json()["lines"][0]["unit_price"])

    def test_product_deactivated_after_adding_is_rejected_at_checkout(self):
        self.variant.product.is_approved = False
        self.variant.product.save(update_fields=("is_approved",))

        response = self.checkout()

        self.assertEqual(response.status_code, 400)
        self.assertIn("no longer available", response.json()["error"])
        self.assertEqual(Order.objects.count(), 0)

    def test_insufficient_stock_is_rejected_and_reserves_nothing(self):
        self.variant.stock_on_hand = 1
        self.variant.save(update_fields=("stock_on_hand",))

        response = self.checkout()

        self.assertEqual(response.status_code, 400)
        self.assertIn("does not have enough stock", response.json()["error"])
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.reserved_quantity, 0)
        self.assertEqual(Order.objects.count(), 0)

    def test_repeating_the_same_idempotency_key_returns_the_original_order(self):
        first = self.checkout(idempotency_key="checkout-1")
        second = self.checkout(idempotency_key="checkout-1")

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.json()["code"], second.json()["code"])
        self.assertEqual(Order.objects.count(), 1)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.reserved_quantity, 2)

    def test_invalid_customer_details_are_rejected_field_by_field(self):
        cases = {
            "name": {**CUSTOMER, "name": ""},
            "phone": {**CUSTOMER, "phone": "12345"},
            "city": {**CUSTOMER, "city": ""},
            "address": {**CUSTOMER, "address": "کوتاه"},
            "note": {**CUSTOMER, "note": "x" * 301},
        }

        for field, customer in cases.items():
            with self.subTest(field=field):
                response = self.checkout(customer=customer)
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json()["fields"])
        self.assertEqual(Order.objects.count(), 0)

    def test_order_lookup_requires_the_matching_phone(self):
        code = self.checkout().json()["code"]

        good = self.client.get(f"/api/orders/{code}/", {"phone": CUSTOMER["phone"]})
        bad = self.client.get(f"/api/orders/{code}/", {"phone": "09120000000"})
        unknown = self.client.get("/api/orders/SGZZZZZZZZ/", {"phone": CUSTOMER["phone"]})
        missing = self.client.get(f"/api/orders/{code}/")

        self.assertEqual(good.status_code, 200)
        self.assertEqual(bad.status_code, 404)
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(bad.json(), unknown.json())

    def test_lookup_masks_the_phone_number(self):
        code = self.checkout().json()["code"]

        payload = self.client.get(f"/api/orders/{code}/", {"phone": CUSTOMER["phone"]}).json()

        self.assertEqual(payload["customer"]["phone"], "0912***4567")
        self.assertNotIn(CUSTOMER["phone"], str(payload))

    def test_order_list_endpoint_rejects_unsupported_methods(self):
        response = self.client.get("/api/orders/")

        self.assertEqual(response.status_code, 405)

    def test_checkout_with_a_cart_from_another_session_is_not_possible(self):
        other = self.client_class()
        other.post("/api/cart/items/", {"product": "order-fixture", "quantity": 1}, content_type="application/json")
        self.client.delete("/api/cart/")

        response = self.checkout()

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Cart is empty.")
        self.assertEqual(Order.objects.count(), 0)


class OrderCsrfTests(TestCase):
    def setUp(self):
        make_variant("csrf-order")
        client = self.client_class(enforce_csrf_checks=True)
        client.get("/api/cart/")
        token = client.cookies["csrftoken"].value
        client.post(
            "/api/cart/items/",
            {"product": "csrf-order", "quantity": 1},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.client = client
        self.token = token

    def test_checkout_without_a_csrf_token_is_forbidden(self):
        fresh = self.client_class(enforce_csrf_checks=True)
        fresh.cookies = self.client.cookies

        response = fresh.post("/api/orders/", {"customer": CUSTOMER}, content_type="application/json")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(Order.objects.count(), 0)

    def test_checkout_with_the_token_succeeds(self):
        response = self.client.post(
            "/api/orders/", {"customer": CUSTOMER}, content_type="application/json", HTTP_X_CSRFTOKEN=self.token
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(Order.objects.count(), 1)
