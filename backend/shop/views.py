import json

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .catalog import list_public_products
from .models import ProductVariant
from .pricing import quote_merchandise


@require_GET
def product_list(request):
    return JsonResponse({"results": list_public_products()})


@csrf_exempt  # This endpoint only validates a quote; it creates no order or other state.
@require_POST
def selection_quote(request):
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _quote_error("Request body must be valid JSON.", status=400)

    if not isinstance(payload, dict) or set(payload) != {"items"} or not isinstance(payload["items"], list):
        return _quote_error("Provide an items list.", status=400)

    requested_items = payload["items"]
    if not requested_items:
        response = JsonResponse({"items": [], "total": "0.00", "currency_code": None})
        response["Cache-Control"] = "no-store"
        return response

    variant_ids = []
    quantities = {}
    for item in requested_items:
        if not isinstance(item, dict) or set(item) != {"variant_id", "quantity"}:
            return _quote_error("Each item must contain only variant_id and quantity.", status=400)
        variant_id = item["variant_id"]
        quantity = item["quantity"]
        if isinstance(variant_id, bool) or not isinstance(variant_id, int) or variant_id <= 0:
            return _quote_error("variant_id must be a positive integer.", status=400)
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            return _quote_error("quantity must be a positive integer.", status=400)
        if variant_id in quantities:
            return _quote_error("Duplicate variants must be combined into one item.", status=400)
        variant_ids.append(variant_id)
        quantities[variant_id] = quantity

    try:
        with transaction.atomic():
            variants = list(
                ProductVariant.objects.select_for_update()
                .select_related("product")
                .filter(
                    pk__in=variant_ids,
                    is_active=True,
                    product__is_active=True,
                    product__is_approved=True,
                )
            )
            by_id = {variant.pk: variant for variant in variants}
            if len(by_id) != len(variant_ids) or any(
                by_id[variant_id].stock_on_hand < quantity
                for variant_id, quantity in quantities.items()
                if variant_id in by_id
            ):
                return _quote_error("One or more selected items are unavailable.", status=409)

            quote = quote_merchandise(quantities)
            quote_items = [
                {
                    "variant_id": line.variant_id,
                    "product_id": by_id[line.variant_id].product.slug,
                    "product_name": by_id[line.variant_id].product.name,
                    "sku": by_id[line.variant_id].sku,
                    "quantity": line.quantity,
                    "unit_price": format(line.unit_price, ".2f"),
                    "line_total": format(line.subtotal, ".2f"),
                    "currency_code": quote.currency_code,
                }
                for line in quote.lines
            ]
    except ValidationError as error:
        message = error.messages[0]
        status = 400 if "single currency" in message else 409
        return _quote_error(message, status=status)

    response = JsonResponse(
        {"items": quote_items, "total": format(quote.total, ".2f"), "currency_code": quote.currency_code}
    )
    response["Cache-Control"] = "no-store"
    return response


def _quote_error(message, *, status):
    response = JsonResponse({"error": message}, status=status)
    response["Cache-Control"] = "no-store"
    return response
