"""Order placement and lifecycle.

An order is a snapshot: names, SKUs, and prices are copied at checkout time so
later catalog edits cannot rewrite history. Stock is reserved here and released
or consumed by the operator transitions, never by a browser request.
"""

import re
import secrets
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from .models import Cart, Order, OrderItem, ProductVariant
from .services import adjust_stock

ORDER_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
ORDER_CODE_LENGTH = 8
PHONE_PATTERN = re.compile(r"^09\d{9}$")
MAX_ATTEMPTS = 5


def place_order(*, session_key, customer, idempotency_key=None):
    """Turn the session cart into one durable order and reserve its stock."""
    details = clean_customer(customer)
    idempotency_key = _clean_idempotency_key(idempotency_key)

    if idempotency_key:
        replay = Order.objects.filter(idempotency_key=idempotency_key).first()
        if replay is not None:
            return replay

    if not session_key:
        raise ValidationError("Cart is empty.")

    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(session_key=session_key).first()
        if cart is None:
            raise ValidationError("Cart is empty.")

        items = list(cart.items.select_related("variant", "variant__product"))
        if not items:
            raise ValidationError("Cart is empty.")

        variants = {
            variant.pk: variant
            for variant in ProductVariant.objects.select_for_update()
            .select_related("product")
            .filter(pk__in=[item.variant_id for item in items])
        }

        lines, subtotal, currencies, unpriced = _snapshot(items, variants)

        order = _create_order(
            details=details,
            idempotency_key=idempotency_key,
            subtotal=subtotal,
            currency_code=currencies.pop() if len(currencies) == 1 else None,
            has_unpriced_lines=unpriced,
        )
        if order is None:  # an identical idempotent request won the race
            return Order.objects.get(idempotency_key=idempotency_key)

        for line in lines:
            OrderItem.objects.create(order=order, **line)
            variant = variants[line["variant"].pk]
            variant.reserved_quantity += line["quantity"]
            variant.save(update_fields=("reserved_quantity", "updated_at"))

        cart.items.all().delete()
        cart.save(update_fields=("updated_at",))
        return order


def cancel_order(order, *, actor=None):
    """Cancel a submitted or confirmed order and give its reservation back."""
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.status not in (Order.Status.SUBMITTED, Order.Status.CONFIRMED):
            raise ValidationError("Only submitted or confirmed orders can be cancelled.")

        for item in order.items.all():
            variant = ProductVariant.objects.select_for_update().get(pk=item.variant_id)
            variant.reserved_quantity = max(0, variant.reserved_quantity - item.quantity)
            variant.save(update_fields=("reserved_quantity", "updated_at"))

        order.status = Order.Status.CANCELLED
        order.save(update_fields=("status", "updated_at"))
        return order


def confirm_order(order):
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.status != Order.Status.SUBMITTED:
            raise ValidationError("Only a submitted order can be confirmed.")
        order.status = Order.Status.CONFIRMED
        order.save(update_fields=("status", "updated_at"))
        return order


def fulfil_order(order, *, actor):
    """Consume the reservation and move the stock through the audited service."""
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.status != Order.Status.CONFIRMED:
            raise ValidationError("Confirm the order before fulfilling it.")

        items = list(order.items.all())
        for item in items:
            variant = ProductVariant.objects.select_for_update().get(pk=item.variant_id)
            variant.reserved_quantity = max(0, variant.reserved_quantity - item.quantity)
            variant.save(update_fields=("reserved_quantity", "updated_at"))

        for item in items:
            adjust_stock(
                variant_id=item.variant_id,
                delta=-item.quantity,
                reason=f"Order {order.code} fulfilled",
                actor=actor,
            )

        order.status = Order.Status.FULFILLED
        order.save(update_fields=("status", "updated_at"))
        return order


def lookup_order(*, code, phone):
    """Only a matching code and phone find an order."""
    order = (
        Order.objects.filter(code=code.strip().upper(), customer_phone=(phone or "").strip())
        .prefetch_related("items")
        .first()
    )
    return order


def serialize_order(order, *, mask_phone=True):
    phone = order.customer_phone
    if mask_phone and len(phone) >= 11:
        phone = f"{phone[:4]}***{phone[-4:]}"

    return {
        "code": order.code,
        "status": order.status,
        "status_label": order.get_status_display(),
        "payment_status": order.payment_status,
        "shipping_method": order.shipping_method,
        "created_at": order.created_at.isoformat(),
        "subtotal": format(order.subtotal, ".2f") if order.subtotal is not None else None,
        "currency_code": order.currency_code or None,
        "has_unpriced_lines": order.has_unpriced_lines,
        "customer": {
            "name": order.customer_name,
            "phone": phone,
            "city": order.city,
            "address": order.address,
            "note": order.note,
        },
        "lines": [
            {
                "sku": item.sku,
                "name": item.product_name,
                "quantity": item.quantity,
                "unit_price": format(item.unit_price, ".2f") if item.unit_price is not None else None,
                "line_total": format(item.line_total, ".2f") if item.line_total is not None else None,
            }
            for item in order.items.all()
        ],
    }


def clean_customer(customer):
    """Collect only what delivering the order needs."""
    if not isinstance(customer, dict):
        raise ValidationError("Customer details are required.")

    name = str(customer.get("name") or "").strip()
    phone = str(customer.get("phone") or "").strip()
    city = str(customer.get("city") or "").strip()
    address = str(customer.get("address") or "").strip()
    note = str(customer.get("note") or "").strip()

    errors = {}
    if not 2 <= len(name) <= 120:
        errors["name"] = "A name between 2 and 120 characters is required."
    if not PHONE_PATTERN.match(phone):
        errors["phone"] = "Use an Iranian mobile number, for example 09121234567."
    if not 2 <= len(city) <= 80:
        errors["city"] = "A city between 2 and 80 characters is required."
    if not 10 <= len(address) <= 400:
        errors["address"] = "An address between 10 and 400 characters is required."
    if len(note) > 300:
        errors["note"] = "The note must be 300 characters or fewer."
    if errors:
        raise ValidationError(errors)

    return {"name": name, "phone": phone, "city": city, "address": address, "note": note}


def _snapshot(items, variants):
    lines = []
    subtotal = Decimal("0")
    currencies = set()
    unpriced = False

    for item in items:
        variant = variants.get(item.variant_id)
        if variant is None:
            raise ValidationError("An item in the cart is no longer available.")
        product = variant.product
        if not (variant.is_active and product.is_active and product.is_approved):
            raise ValidationError(f"{product.name} is no longer available.")
        if variant.available_quantity < item.quantity:
            raise ValidationError(f"{product.name} does not have enough stock.")

        unit_price = variant.price_amount
        line_total = None
        if unit_price is not None and variant.currency_code:
            line_total = unit_price * item.quantity
            subtotal += line_total
            currencies.add(variant.currency_code)
        else:
            unpriced = True

        lines.append(
            {
                "variant": variant,
                "product_name": product.name,
                "sku": variant.sku,
                "quantity": item.quantity,
                "unit_price": unit_price,
                "line_total": line_total,
            }
        )

    total = subtotal if not unpriced and len(currencies) == 1 else None
    return lines, total, currencies, unpriced


def _create_order(*, details, idempotency_key, subtotal, currency_code, has_unpriced_lines):
    """Insert the order, retrying the random code and resolving idempotent races."""
    for _attempt in range(MAX_ATTEMPTS):
        try:
            with transaction.atomic():
                return Order.objects.create(
                    code=_new_code(),
                    idempotency_key=idempotency_key,
                    customer_name=details["name"],
                    customer_phone=details["phone"],
                    city=details["city"],
                    address=details["address"],
                    note=details["note"],
                    subtotal=subtotal,
                    currency_code=currency_code or "",
                    has_unpriced_lines=has_unpriced_lines,
                )
        except IntegrityError:
            if idempotency_key and Order.objects.filter(idempotency_key=idempotency_key).exists():
                return None
            continue
    raise ValidationError("Could not allocate an order code; please retry.")


def _new_code():
    body = "".join(secrets.choice(ORDER_CODE_ALPHABET) for _ in range(ORDER_CODE_LENGTH))
    return f"SG{body}"


def _clean_idempotency_key(value):
    if value is None:
        return None
    key = str(value).strip()
    if not key:
        return None
    if len(key) > 64:
        raise ValidationError("The idempotency key is too long.")
    return key
