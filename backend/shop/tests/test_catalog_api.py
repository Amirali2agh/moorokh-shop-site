import json
from decimal import Decimal

from django.test import TestCase


class PublicCatalogContractTests(TestCase):
    def test_empty_catalog_is_a_successful_read_until_approved_products_are_added(self):
        response = self.client.get("/api/products")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"results": []})

    def test_public_read_includes_only_approved_active_products_and_safe_variant_data(self):
        from shop.models import Product, ProductVariant

        approved = Product.objects.create(
            slug="approved-fixture",
            name="Approved test product",
            category="test-category",
            description="Synthetic test fixture",
            specifications={"size": "fixture"},
            image_url="/static/fixture.webp",
            is_active=True,
            is_approved=True,
        )
        first_variant = ProductVariant.objects.create(
            product=approved,
            sku="FIXTURE-001",
            label="Small",
            attributes={"size": "small"},
            price_amount=Decimal("125.00"),
            currency_code="TEST",
            stock_on_hand=7,
            is_active=True,
        )
        second_variant = ProductVariant.objects.create(
            product=approved,
            sku="FIXTURE-005",
            price_amount=None,
            currency_code="",
            stock_on_hand=0,
            is_active=True,
        )
        unapproved = Product.objects.create(
            slug="unapproved-fixture", name="Must stay hidden", is_active=True, is_approved=False
        )
        ProductVariant.objects.create(product=unapproved, sku="FIXTURE-002", is_active=True, stock_on_hand=4)
        inactive = Product.objects.create(
            slug="inactive-fixture", name="Must stay hidden too", is_active=False, is_approved=True
        )
        ProductVariant.objects.create(product=inactive, sku="FIXTURE-003", is_active=True, stock_on_hand=4)
        no_active_variant = Product.objects.create(
            slug="no-active-variant", name="No sellable variant", is_active=True, is_approved=True
        )
        ProductVariant.objects.create(product=no_active_variant, sku="FIXTURE-004", is_active=False, stock_on_hand=4)

        response = self.client.get("/api/products")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "results": [
                    {
                        "id": "approved-fixture",
                        "name": "Approved test product",
                        "category": "test-category",
                        "description": "Synthetic test fixture",
                        "specifications": {"size": "fixture"},
                        "image_url": "/static/fixture.webp",
                        "variants": [
                            {
                                "id": first_variant.pk,
                                "sku": "FIXTURE-001",
                                "label": "Small",
                                "attributes": {"size": "small"},
                                "price_amount": "125.00",
                                "currency_code": "TEST",
                                "is_available": True,
                            },
                            {
                                "id": second_variant.pk,
                                "sku": "FIXTURE-005",
                                "label": "",
                                "attributes": {},
                                "price_amount": None,
                                "currency_code": None,
                                "is_available": False,
                            }
                        ],
                    }
                ]
            },
        )
        self.assertNotIn("stock_on_hand", response.json()["results"][0]["variants"][0])

    def test_public_catalog_rejects_browser_writes(self):
        response = self.client.post("/api/products", data='{"price_amount":"1.00"}', content_type="application/json")

        self.assertEqual(response.status_code, 405)

    def make_sellable_variant(self, *, stock=3):
        from shop.models import Product, ProductVariant

        product = Product.objects.create(
            slug="quote-fixture",
            name="Quote test product",
            is_active=True,
            is_approved=True,
        )
        return ProductVariant.objects.create(
            product=product,
            sku="QUOTE-001",
            price_amount=Decimal("125.00"),
            currency_code="TEST",
            stock_on_hand=stock,
            is_active=True,
        )

    def test_selection_quote_uses_catalog_price_and_does_not_reserve_stock(self):
        from shop.models import StockAdjustment

        variant = self.make_sellable_variant()

        response = self.client.post(
            "/api/selection/quote",
            data=json.dumps({"items": [{"variant_id": variant.pk, "quantity": 2}]}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(
            response.json(),
            {
                "items": [
                    {
                        "variant_id": variant.pk,
                        "product_id": "quote-fixture",
                        "product_name": "Quote test product",
                        "sku": "QUOTE-001",
                        "quantity": 2,
                        "unit_price": "125.00",
                        "line_total": "250.00",
                        "currency_code": "TEST",
                    }
                ],
                "total": "250.00",
                "currency_code": "TEST",
            },
        )
        variant.refresh_from_db()
        self.assertEqual(variant.stock_on_hand, 3)
        self.assertEqual(StockAdjustment.objects.count(), 0)

    def test_selection_quote_rejects_client_supplied_prices(self):
        variant = self.make_sellable_variant()

        response = self.client.post(
            "/api/selection/quote",
            data=json.dumps(
                {"items": [{"variant_id": variant.pk, "quantity": 1, "price_amount": "0.01"}]}
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)

    def test_selection_quote_rejects_unavailable_or_unknown_variants(self):
        variant = self.make_sellable_variant(stock=2)

        unavailable = self.client.post(
            "/api/selection/quote",
            data=json.dumps({"items": [{"variant_id": variant.pk, "quantity": 3}]}),
            content_type="application/json",
        )
        unknown = self.client.post(
            "/api/selection/quote",
            data=json.dumps({"items": [{"variant_id": 999999, "quantity": 1}]}),
            content_type="application/json",
        )

        self.assertEqual(unavailable.status_code, 409)
        self.assertEqual(unknown.status_code, 409)
