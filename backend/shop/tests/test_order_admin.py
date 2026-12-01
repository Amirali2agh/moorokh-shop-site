from decimal import Decimal

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import TestCase

from shop.models import Cart, CartItem, Order, Product, ProductVariant, StockAdjustment
from shop.orders import place_order

CUSTOMER = {
    "name": "سارا محمدی",
    "phone": "09121234567",
    "city": "تهران",
    "address": "خیابان ولیعصر، پلاک ۱۲، واحد ۳",
}


class OrderAdminTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username="root", email="root@example.invalid", password="test-only-password"
        )
        self.client.force_login(self.admin)
        product = Product.objects.create(slug="admin-order", name="Admin order", is_active=True, is_approved=True)
        self.variant = ProductVariant.objects.create(
            product=product,
            sku="ADMIN-ORDER",
            price_amount=Decimal("800.00"),
            currency_code="IRR",
            stock_on_hand=4,
            is_active=True,
        )
        cart = Cart.objects.create(session_key="admin-order-session")
        CartItem.objects.create(cart=cart, variant=self.variant, quantity=2)
        self.order = place_order(session_key="admin-order-session", customer=CUSTOMER)

    def run_action(self, name):
        return self.client.post(
            "/admin/shop/order/",
            {"action": name, "_selected_action": [str(self.order.pk)]},
            follow=True,
        )

    def test_public_users_cannot_open_the_order_screen(self):
        self.client.logout()

        response = self.client.get("/admin/shop/order/")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_order_list_and_detail_render_for_staff(self):
        listing = self.client.get("/admin/shop/order/")
        detail = self.client.get(f"/admin/shop/order/{self.order.pk}/change/")

        self.assertEqual(listing.status_code, 200)
        self.assertEqual(detail.status_code, 200)
        self.assertContains(listing, self.order.code)

    def test_confirm_action_moves_the_order_forward(self):
        response = self.run_action("mark_confirmed")

        self.order.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.order.status, Order.Status.CONFIRMED)

    def test_cancel_action_releases_the_reservation(self):
        self.run_action("mark_cancelled")

        self.order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CANCELLED)
        self.assertEqual(self.variant.reserved_quantity, 0)
        self.assertEqual(self.variant.stock_on_hand, 4)

    def test_fulfil_action_deducts_stock_and_writes_the_audit_trail(self):
        self.run_action("mark_confirmed")

        self.run_action("mark_fulfilled")

        self.order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.FULFILLED)
        self.assertEqual(self.variant.stock_on_hand, 2)
        self.assertEqual(self.variant.reserved_quantity, 0)
        record = StockAdjustment.objects.get(variant=self.variant)
        self.assertEqual(record.delta, -2)
        self.assertEqual(record.actor, self.admin)

    def test_fulfilling_before_confirming_reports_an_error_and_changes_nothing(self):
        response = self.run_action("mark_fulfilled")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.SUBMITTED)
        self.assertContains(response, "Confirm the order before fulfilling it.")

    def test_orders_cannot_be_added_or_deleted_from_the_admin(self):
        registry = admin.site._registry[Order]
        request = type("Request", (), {"user": self.admin})()

        self.assertFalse(registry.has_add_permission(request))
        self.assertFalse(registry.has_delete_permission(request))
