from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q


class Product(models.Model):
    slug = models.SlugField(max_length=160, unique=True)
    name = models.CharField(max_length=200)
    category = models.CharField(max_length=100, blank=True)
    description = models.TextField(blank=True)
    specifications = models.JSONField(default=dict, blank=True)
    image_url = models.CharField(max_length=500, blank=True)
    is_active = models.BooleanField(default=False)
    is_approved = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name


class ProductVariant(models.Model):
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="variants")
    sku = models.CharField(max_length=80, unique=True)
    label = models.CharField(max_length=160, blank=True)
    attributes = models.JSONField(default=dict, blank=True)
    price_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    currency_code = models.CharField(max_length=12, blank=True)
    stock_on_hand = models.PositiveBigIntegerField(default=0)
    reserved_quantity = models.PositiveBigIntegerField(default=0)
    is_active = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("product__name", "sku")
        constraints = [
            models.CheckConstraint(
                condition=Q(price_amount__isnull=True, currency_code="")
                | (Q(price_amount__isnull=False) & ~Q(currency_code="")),
                name="shop_variant_price_currency_pair",
            ),
            models.CheckConstraint(
                condition=Q(price_amount__isnull=True) | Q(price_amount__gt=0),
                name="shop_variant_price_positive",
            ),
            models.CheckConstraint(
                condition=Q(stock_on_hand__gte=0),
                name="shop_variant_stock_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(reserved_quantity__lte=models.F("stock_on_hand")),
                name="shop_variant_reserved_within_stock",
            ),
        ]

    @property
    def available_quantity(self):
        """Units a new order may still take."""
        return self.stock_on_hand - self.reserved_quantity

    def clean(self):
        errors = {}
        if self.price_amount is None and self.currency_code:
            errors["currency_code"] = "Currency must be empty when no price is set."
        elif self.price_amount is not None and not self.currency_code:
            errors["currency_code"] = "Currency is required when a price is set."
        if self.price_amount is not None and self.price_amount <= 0:
            errors["price_amount"] = "Price must be greater than zero."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.product.name} — {self.sku}"


class Cart(models.Model):
    """Anonymous cart owned by one Django session; stores no customer data."""

    session_key = models.CharField(max_length=40, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-updated_at", "-pk")

    def __str__(self):
        return f"Cart {self.session_key}"


class CartItem(models.Model):
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name="items")
    variant = models.ForeignKey(ProductVariant, on_delete=models.PROTECT, related_name="cart_items")
    quantity = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("variant__sku",)
        constraints = [
            models.UniqueConstraint(fields=("cart", "variant"), name="shop_cartitem_one_line_per_variant"),
            models.CheckConstraint(condition=Q(quantity__gte=1), name="shop_cartitem_quantity_positive"),
        ]

    def __str__(self):
        return f"{self.variant.sku} × {self.quantity}"


class Order(models.Model):
    """One submitted order: a snapshot of the cart plus delivery contact data."""

    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Submitted"
        CONFIRMED = "confirmed", "Confirmed"
        FULFILLED = "fulfilled", "Fulfilled"
        CANCELLED = "cancelled", "Cancelled"

    class PaymentStatus(models.TextChoices):
        UNPAID = "unpaid", "Unpaid"
        PAID = "paid", "Paid"
        REFUNDED = "refunded", "Refunded"

    code = models.CharField(max_length=16, unique=True)
    idempotency_key = models.CharField(max_length=64, unique=True, null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SUBMITTED)
    payment_status = models.CharField(
        max_length=16, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID
    )
    customer_name = models.CharField(max_length=120)
    customer_phone = models.CharField(max_length=20)
    city = models.CharField(max_length=80)
    address = models.TextField(max_length=400)
    note = models.CharField(max_length=300, blank=True)
    shipping_method = models.CharField(max_length=40, default="courier_cash")
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    currency_code = models.CharField(max_length=12, blank=True)
    has_unpriced_lines = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "-pk")

    def __str__(self):
        return f"{self.code} — {self.get_status_display()}"


class OrderItem(models.Model):
    """An immutable snapshot; catalog edits must never rewrite an order."""

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    variant = models.ForeignKey(ProductVariant, on_delete=models.PROTECT, related_name="order_items")
    product_name = models.CharField(max_length=200)
    sku = models.CharField(max_length=80)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    line_total = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ("sku",)
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gte=1), name="shop_orderitem_quantity_positive"),
        ]

    def __str__(self):
        return f"{self.sku} × {self.quantity}"


class AppendOnlyModel(models.Model):
    append_only_message = "Records are append-only."

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(self.append_only_message)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(self.append_only_message)


class CatalogAudit(AppendOnlyModel):
    append_only_message = "Catalog audit records are append-only."

    class ObjectType(models.TextChoices):
        PRODUCT = "product", "Product"
        VARIANT = "variant", "Variant"

    class Action(models.TextChoices):
        CREATED = "created", "Created"
        UPDATED = "updated", "Updated"

    object_type = models.CharField(max_length=16, choices=ObjectType.choices)
    object_id = models.PositiveBigIntegerField()
    action = models.CharField(max_length=16, choices=Action.choices)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    before_state = models.JSONField(null=True, blank=True)
    after_state = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")

    def __str__(self):
        return f"{self.object_type} {self.object_id}: {self.action}"


class StockAdjustment(AppendOnlyModel):
    append_only_message = "Stock adjustment records are append-only."

    variant = models.ForeignKey(ProductVariant, on_delete=models.PROTECT, related_name="stock_adjustments")
    delta = models.BigIntegerField()
    resulting_quantity = models.PositiveBigIntegerField()
    reason = models.CharField(max_length=240)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.CheckConstraint(condition=~Q(delta=0), name="shop_stock_adjustment_nonzero_delta"),
        ]

    def __str__(self):
        return f"{self.variant.sku}: {self.delta:+d} → {self.resulting_quantity}"
