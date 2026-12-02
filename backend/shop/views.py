import json

from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import cart as cart_service
from . import orders as order_service
from .catalog import list_public_products


@require_GET
def product_list(request):
    return JsonResponse({"results": list_public_products()})


def _session_key(request):
    """Every cart request needs a session; the session key is the cart owner."""
    if not request.session.session_key:
        request.session.create()
    return request.session.session_key


def _json_body(request):
    if not request.body:
        return {}
    try:
        payload = json.loads(request.body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValidationError("Request body must be valid JSON.") from exc
    if not isinstance(payload, dict):
        raise ValidationError("Request body must be a JSON object.")
    return payload


def _reference(request, payload=None, path_slug=None):
    """Product reference from the body, the path, or the query string."""
    payload = payload or {}
    return {
        "product_slug": payload.get("product") or path_slug or request.GET.get("product"),
        "sku": payload.get("sku") or request.GET.get("sku") or None,
    }


def _error(message, status=400):
    return JsonResponse(message if isinstance(message, dict) else {"error": message}, status=status)


def _validation_error(exc):
    """Report field errors separately so a form can point at the right input."""
    fields = getattr(exc, "message_dict", None)
    message = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
    payload = {"error": message}
    if fields:
        payload["fields"] = {name: list(messages) for name, messages in fields.items()}
    return _error(payload)


@require_http_methods(["GET", "DELETE"])
@ensure_csrf_cookie
def cart_endpoint(request):
    """Read the cart, or empty it with DELETE, for the owning session."""
    session_key = _session_key(request)
    if request.method == "DELETE":
        cart = cart_service.clear(session_key=session_key)
    else:
        cart = cart_service.cart_for_session(session_key)
    return JsonResponse(cart_service.serialize_cart(cart))


@require_POST
def cart_add(request):
    try:
        payload = _json_body(request)
        cart = cart_service.add_item(
            session_key=_session_key(request),
            quantity=payload.get("quantity", 1),
            **_reference(request, payload),
        )
    except ValidationError as exc:
        return _validation_error(exc)
    return JsonResponse(cart_service.serialize_cart(cart))


@require_http_methods(["PATCH", "PUT", "DELETE"])
def cart_item(request, product_slug):
    session_key = _session_key(request)
    try:
        payload = _json_body(request) if request.method in ("PATCH", "PUT") else {}
        if request.method == "DELETE":
            cart = cart_service.remove_item(
                session_key=session_key, **_reference(request, payload, product_slug)
            )
        else:
            if "quantity" not in payload:
                return _error("A quantity is required.")
            cart = cart_service.set_quantity(
                session_key=session_key,
                quantity=payload.get("quantity"),
                **_reference(request, payload, product_slug),
            )
    except ValidationError as exc:
        return _validation_error(exc)
    return JsonResponse(cart_service.serialize_cart(cart))


@require_POST
def order_create(request):
    """Place one order from the session cart, idempotently."""
    try:
        payload = _json_body(request)
        order = order_service.place_order(
            session_key=_session_key(request),
            customer=payload.get("customer"),
            idempotency_key=payload.get("idempotency_key"),
        )
    except ValidationError as exc:
        return _validation_error(exc)
    return JsonResponse(order_service.serialize_order(order), status=201)


@require_GET
def order_detail(request, code):
    """Look an order up; a wrong code and a wrong phone look identical."""
    order = order_service.lookup_order(code=code, phone=request.GET.get("phone", ""))
    if order is None:
        return _error("Order not found.", status=404)
    return JsonResponse(order_service.serialize_order(order))
