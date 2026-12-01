from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature

from shop.cart import add_item
from shop.models import Cart, CartItem, Order, Product, ProductVariant, StockAdjustment
from shop.orders import cancel_order, confirm_order, fulfil_order, place_order
from shop.services import adjust_stock

CUSTOMER = {
    "name": "سارا محمدی",
    "phone": "09121234567",
    "city": "تهران",
    "address": "خیابان ولیعصر، پلاک ۱۲، واحد ۳",
}


def make_variant(slug="lifecycle", *, stock=5, price="1000.00"):
    product = Product.objects.create(slug=slug, name=f"Lifecycle {slug}", is_active=True, is_approved=True)
    return ProductVariant.objects.create(
        product=product,
        sku=f"LIFE-{slug.upper()}",
        price_amount=Decimal(price) if price is not None else None,
        currency_code="IRR" if price is not None else "",
        stock_on_hand=stock,
        is_active=True,
    )


def make_operator(username="order-operator"):
    user = get_user_model().objects.create_user(username=username, password="test-only-password", is_staff=True)
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="shop", codename="add_stockadjustment")
    )
    return user


class OrderLifecycleTests(TestCase):
    def setUp(self):
        self.session_key = "order-lifecycle-session"
        self.variant = make_variant()
        self.session = Cart.objects.create(session_key=self.session_key)
        CartItem.objects.create(cart=self.session, variant=self.variant, quantity=2)
        self.order = place_order(session_key=self.session_key, customer=CUSTOMER)

    def test_placing_an_order_moves_the_cart_into_the_order(self):
        self.assertEqual(self.order.items.count(), 1)
        self.assertEqual(CartItem.objects.count(), 0)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.reserved_quantity, 2)

    def test_confirmed_order_can_be_fulfilled_and_consumes_stock(self):
        operator = make_operator()
        confirm_order(self.order)

        fulfil_order(self.order, actor=operator)

        self.order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.FULFILLED)
        self.assertEqual(self.variant.stock_on_hand, 3)
        self.assertEqual(self.variant.reserved_quantity, 0)
        adjustment = StockAdjustment.objects.get(variant=self.variant)
        self.assertEqual(adjustment.delta, -2)
        self.assertEqual(adjustment.actor, operator)
        self.assertIn(self.order.code, adjustment.reason)

    def test_fulfilling_an_unconfirmed_order_is_rejected(self):
        operator = make_operator("order-operator-2")

        with self.assertRaisesMessage(ValidationError, "Confirm the order before fulfilling it."):
            fulfil_order(self.order, actor=operator)

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.SUBMITTED)

    def test_cancelling_releases_the_reservation_without_touching_stock(self):
        cancel_order(self.order)

        self.order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CANCELLED)
        self.assertEqual(self.variant.reserved_quantity, 0)
        self.assertEqual(self.variant.stock_on_hand, 5)

    def test_cancelling_twice_is_rejected(self):
        cancel_order(self.order)

        with self.assertRaisesMessage(ValidationError, "Only submitted or confirmed orders can be cancelled."):
            cancel_order(self.order)

    def test_confirming_twice_is_rejected(self):
        confirm_order(self.order)

        with self.assertRaisesMessage(ValidationError, "Only a submitted order can be confirmed."):
            confirm_order(self.order)

    def test_cancelling_a_fulfilled_order_is_rejected(self):
        operator = make_operator("order-operator-3")
        confirm_order(self.order)
        fulfil_order(self.order, actor=operator)

        with self.assertRaises(ValidationError):
            cancel_order(self.order)

    def test_stock_cannot_be_adjusted_below_a_reservation(self):
        operator = make_operator("order-operator-4")

        with self.assertRaisesMessage(
            ValidationError, "Stock cannot be reduced below the quantity reserved by orders."
        ):
            adjust_stock(variant_id=self.variant.pk, delta=-4, reason="shrinkage", actor=operator)

        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_on_hand, 5)

    def test_reserved_stock_is_not_offered_to_the_cart(self):
        self.variant.stock_on_hand = 3
        self.variant.reserved_quantity = 2
        self.variant.save(update_fields=("stock_on_hand", "reserved_quantity"))

        with self.assertRaises(ValidationError):
            add_item(session_key="another-session", product_slug="lifecycle", quantity=2)

    def test_ordering_an_unpriced_line_creates_an_inquiry_order(self):
        variant = make_variant("inquiry", price=None)
        cart = Cart.objects.create(session_key="inquiry-session")
        CartItem.objects.create(cart=cart, variant=variant, quantity=1)

        order = place_order(session_key="inquiry-session", customer=CUSTOMER)

        self.assertIsNone(order.subtotal)
        self.assertTrue(order.has_unpriced_lines)
        self.assertIsNone(order.items.get().unit_price)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentCheckoutTests(TransactionTestCase):
    """The last available unit must not be sold to two orders."""

    reset_sequences = True

    def test_two_concurrent_checkouts_cannot_take_the_last_unit(self):
        variant = ProductVariant.objects.create(
            product=Product.objects.create(
                slug="race-order", name="Race order", is_active=True, is_approved=True
            ),
            sku="RACE-ORDER",
            price_amount=Decimal("100.00"),
            currency_code="IRR",
            stock_on_hand=1,
            is_active=True,
        )
        for session_key in ("race-a", "race-b"):
            CartItem.objects.create(
                cart=Cart.objects.create(session_key=session_key), variant=variant, quantity=1
            )

        gate = Barrier(2)

        def checkout(session_key):
            from django.db import close_old_connections

            close_old_connections()
            try:
                gate.wait(timeout=10)
                try:
                    place_order(session_key=session_key, customer=CUSTOMER)
                    return "accepted"
                except ValidationError:
                    return "rejected"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(checkout, ("race-a", "race-b")))

        variant.refresh_from_db()
        self.assertCountEqual(outcomes, ["accepted", "rejected"])
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(variant.reserved_quantity, 1)
