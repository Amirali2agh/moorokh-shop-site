"""Server-side cart rules for the public storefront.

The cart is owned by the Django session, holds no customer data, and always
resolves products, prices, and availability from the authoritative catalog.
Nothing the browser sends about price, stock, or totals is trusted.
"""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from .models import Cart, CartItem, ProductVariant

MAX_LINE_QUANTITY = 100_000

PUBLIC_VARIANTS = ProductVariant.objects.filter(
    is_active=True,
    product__is_active=True,
    product__is_approved=True,
)


def cart_for_session(session_key):
    """Return the session's cart, creating it on first use."""
    if not session_key:
        raise ValidationError("A cart requires a session.")
    cart, _ = Cart.objects.get_or_create(session_key=session_key)
    return cart


def resolve_variant(*, product_slug=None, sku=None):
    """Resolve a browser-supplied product reference to a sellable variant."""
    if sku:
        variants = PUBLIC_VARIANTS.filter(sku=sku)
    elif product_slug:
        variants = PUBLIC_VARIANTS.filter(product__slug=product_slug)
    else:
        raise ValidationError("A product reference is required.")

    matches = list(variants.select_related("product")[:2])
    if not matches:
        raise ValidationError("Product is not available for sale.")
    if len(matches) > 1:
        raise ValidationError("This product has several variants; choose one by SKU.")
    return matches[0]


def add_item(*, session_key, product_slug=None, sku=None, quantity=1):
    """Add quantity of one variant, merging with an existing line."""
    quantity = _validate_quantity(quantity)
    variant = resolve_variant(product_slug=product_slug, sku=sku)

    with transaction.atomic():
        cart = _locked_cart(session_key)
        variant = _locked_variant(variant.pk)
        _require_stock(variant, quantity)

        item, created = CartItem.objects.select_for_update().get_or_create(
            cart=cart, variant=variant, defaults={"quantity": quantity}
        )
        if not created:
            merged = item.quantity + quantity
            if merged > MAX_LINE_QUANTITY:
                raise ValidationError("Requested quantity is too large.")
            _require_stock(variant, merged)
            item.quantity = merged
            item.save(update_fields=("quantity", "updated_at"))

        cart.save(update_fields=("updated_at",))
        return cart


def set_quantity(*, session_key, product_slug=None, sku=None, quantity):
    """Set an existing line's quantity; zero removes the line."""
    quantity = _validate_quantity(quantity, allow_zero=True)
    variant = resolve_variant(product_slug=product_slug, sku=sku)

    with transaction.atomic():
        cart = _locked_cart(session_key)
        variant = _locked_variant(variant.pk)
        item = CartItem.objects.select_for_update().filter(cart=cart, variant=variant).first()

        if quantity == 0:
            if item is not None:
                item.delete()
                cart.save(update_fields=("updated_at",))
            return cart

        if item is None:
            raise ValidationError("This product is not in the cart.")
        _require_stock(variant, quantity)
        if item.quantity != quantity:
            item.quantity = quantity
            item.save(update_fields=("quantity", "updated_at"))
            cart.save(update_fields=("updated_at",))
        return cart


def remove_item(*, session_key, product_slug=None, sku=None):
    """Remove a line; removing a missing line is a no-op."""
    variant = resolve_variant(product_slug=product_slug, sku=sku)

    with transaction.atomic():
        cart = _locked_cart(session_key)
        deleted, _ = CartItem.objects.filter(cart=cart, variant=variant).delete()
        if deleted:
            cart.save(update_fields=("updated_at",))
        return cart


def clear(*, session_key):
    """Empty the cart; clearing an empty cart is a no-op."""
    with transaction.atomic():
        cart = _locked_cart(session_key)
        if CartItem.objects.filter(cart=cart).delete()[0]:
            cart.save(update_fields=("updated_at",))
        return cart


def serialize_cart(cart):
    """Describe the cart from catalog data only, never from browser input."""
    lines = []
    subtotal = Decimal("0")
    prices_known = True
    currencies = set()
    unavailable = False

    items = cart.items.select_related("variant", "variant__product").order_by("variant__sku")
    for item in items:
        variant = item.variant
        product = variant.product
        sellable = variant.is_active and product.is_active and product.is_approved

        unit_price = variant.price_amount if sellable else None
        currency = variant.currency_code or None
        line_total = None
        if unit_price is not None and currency:
            line_total = unit_price * item.quantity
            subtotal += line_total
            currencies.add(currency)
        else:
            prices_known = False
        if not sellable:
            unavailable = True

        lines.append(
            {
                "variant_id": variant.pk,
                "product_slug": product.slug,
                "sku": variant.sku,
                "name": product.name,
                "label": variant.label,
                "quantity": item.quantity,
                "unit_price": format(unit_price, ".2f") if unit_price is not None else None,
                "currency_code": currency,
                "line_total": format(line_total, ".2f") if line_total is not None else None,
                "is_available": sellable and variant.available_quantity > 0,
                "has_enough_stock": sellable and variant.available_quantity >= item.quantity,
            }
        )

    cart_currency = currencies.pop() if len(currencies) == 1 else None
    return {
        "lines": lines,
        "line_count": len(lines),
        "item_count": sum(line["quantity"] for line in lines),
        "subtotal": format(subtotal, ".2f") if lines and prices_known and cart_currency else None,
        "currency_code": cart_currency,
        "has_unpriced_lines": not prices_known,
        "has_unavailable_lines": unavailable,
    }


def _locked_cart(session_key):
    if not session_key:
        raise ValidationError("A cart requires a session.")
    # get_or_create is race-safe on its own; take the row lock afterwards so the
    # lock order (cart, then variant) stays identical for every mutation.
    Cart.objects.get_or_create(session_key=session_key)
    return Cart.objects.select_for_update().get(session_key=session_key)


def _locked_variant(variant_id):
    variant = ProductVariant.objects.select_for_update().select_related("product").get(pk=variant_id)
    if not (variant.is_active and variant.product.is_active and variant.product.is_approved):
        raise ValidationError("Product is not available for sale.")
    return variant


def _require_stock(variant, quantity):
    if variant.available_quantity < quantity:
        if variant.available_quantity <= 0:
            raise ValidationError("Product is out of stock.")
        raise ValidationError("Requested quantity is not available.")


def _validate_quantity(quantity, *, allow_zero=False):
    if isinstance(quantity, bool):
        raise ValidationError("Quantity must be a whole number.")
    if isinstance(quantity, str):
        try:
            quantity = int(quantity.strip(), 10)
        except ValueError as exc:
            raise ValidationError("Quantity must be a whole number.") from exc
    if not isinstance(quantity, int):
        raise ValidationError("Quantity must be a whole number.")
    minimum = 0 if allow_zero else 1
    if quantity < minimum:
        raise ValidationError("Quantity must be at least 1." if not allow_zero else "Quantity cannot be negative.")
    if quantity > MAX_LINE_QUANTITY:
        raise ValidationError("Requested quantity is too large.")
    return quantity
