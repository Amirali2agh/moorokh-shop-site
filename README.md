# Binux Shop Demo

Persian RTL storefront source. The existing `public/` page is still a demo and is not connected to checkout or payments. This PR adds a backend foundation only; public-page integration is deferred until PR #5 is merged, as required by issue #7.
Persian RTL catalog demo for Sweet Girl hair-care products. Run locally: `python3 -m http.server 8876 --bind 127.0.0.1 --directory public` and open `http://127.0.0.1:8876/`. For hosting, serve only `public/`. No build, backend, payment or external runtime requests; cart and favorites persist in this browser only. The cart supports quantity changes and item removal but doesn't submit orders.

Demo-product approval and provenance are documented in [`PRODUCT.md`](PRODUCT.md). Do not copy demo listings into the backend catalog.

## Backend foundation

- Runtime: Python with Django 5.2.19; production database target: PostgreSQL 18.7.
- Local development defaults to SQLite. No product, price, stock, or demo records are seeded.
- `GET /api/products` returns only products explicitly marked both active and approved, with active variants. Prices are decimal strings or `null`; availability is a boolean, not an exposed stock count.
- Catalog changes are available only through the authenticated Django admin (`/admin/`). Product and variant create/update events store before/after snapshots with the operator. Products and variants are deactivated rather than deleted.
- Stock quantity is read-only in product/variant forms. Adjustments use a separate permission-gated admin form; each append-only record stores operator, delta, reason, and resulting quantity. PostgreSQL triggers prevent hard deletes and rewrites of catalog audit and stock-adjustment history.
- Database constraints reject negative stock, non-positive prices, and a price/currency mismatch. The public API does not accept catalog writes.
- The catalog endpoint is read-only (`POST /api/products` returns 405). There is no cart persistence, checkout, payment, customer messaging, or production deployment in this change.

## Server cart

The storefront's cart is stored server-side for the session that owns the browser cookie. It holds no customer data, needs no login, and resolves every name, price, availability flag, and total from the catalog — a browser-supplied price, currency, or total is ignored. Unpriced demo variants report an inquiry total (`null`) instead of a number.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/cart/` | Read the cart and its server-computed totals |
| `DELETE` | `/api/cart/` | Empty the cart |
| `POST` | `/api/cart/items/` | Add `{"product": "<slug>", "quantity": 1}`; merges repeated adds |
| `PATCH` | `/api/cart/items/<slug>/` | Set `{"quantity": 2}`; `0` removes the line |
| `DELETE` | `/api/cart/items/<slug>/` | Remove the line |

Mutations are CSRF-protected: `GET /api/cart/` issues the `csrftoken` cookie the page must echo in `X-CSRFToken`. Products must be active, approved, and in stock; quantities above available stock are rejected without changing the cart. A product with several active variants must be addressed by `{"sku": "..."}` instead of a slug.

The page enables the server cart when `<meta name="shop-api" content="same">` is present (`same` means same origin; any other non-empty value is used as an API origin, and an empty/`off` value keeps the page browser-only). When the API is unreachable the cart keeps working from `localStorage` and the cart summary says the selection is stored in this browser only. Django's development server serves `public/` itself so the page and the API share an origin without CORS:

```bash
cd backend
. .venv/bin/activate
python manage.py seed_demo_catalog   # DEBUG only: the 14 unapproved demo listings
python manage.py runserver 127.0.0.1:8000
```

Open `http://127.0.0.1:8000/`. `seed_demo_catalog` exists only to exercise the cart locally; it refuses to run when `DJANGO_DEBUG` is false, never runs from a migration, and does not make the demo listings an approved production catalog.

## Orders

Checkout turns the session cart into one durable order:

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/orders/` | Place an order from the cart with customer details |
| `GET` | `/api/orders/<code>/?phone=...` | Look up one order |

`POST /api/orders/` takes `{"customer": {"name", "phone", "city", "address", "note"}, "idempotency_key": "..."}`. The customer block is the minimum needed to deliver an order; the field is validated for an Iranian mobile number, and nothing else about the buyer is stored. Repeating the same idempotency key returns the original order instead of creating a second one, and the order line data is a snapshot: a later price or name change in the catalog does not rewrite history.

An order is created only from the server cart. It revalidates availability and stock under a row lock, so an empty cart, an unavailable product, or a quantity above the remaining stock is rejected and reserves nothing.

### Stock reservation

`ProductVariant.reserved_quantity` commits units to submitted orders. Availability everywhere — the public catalog and the cart — is `stock_on_hand - reserved_quantity`, so a reserved unit is never offered twice. An operator transition releases or consumes the reservation:

| Status | Meaning | Transition |
| --- | --- | --- |
| `submitted` | Received, awaiting the seller | `mark_confirmed` |
| `confirmed` | Accepted for fulfilment | `mark_fulfilled` (deducts stock through the audited stock service) |
| `cancelled` | Released; availability returns | `mark_cancelled` from `submitted` or `confirmed` |
| `fulfilled` | Shipped/completed | terminal |

Orders are managed in the Django admin (`/admin/shop/order/`): read-only data, actions to confirm, cancel, and fulfil, and no add or delete. `payment_status` stays `unpaid` here; verified payments belong to the payment integration follow-up.

### Unpriced demo lines

The demo catalog has no prices, so an order containing unpriced variants is still accepted and carries `subtotal: null` with `has_unpriced_lines: true`. The operator quotes the price with the customer instead of the application inventing one. The storefront shows "پس از اعلام قیمت" wherever a total would go.

## Current storefront preview

```bash
python3 -m http.server 8876 --bind 127.0.0.1 --directory public
```

Open `http://127.0.0.1:8876/`. This preview remains independent of the backend until the storefront-integration follow-up.

## Local backend startup

```bash
cd backend
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000
```

Open `http://127.0.0.1:8000/admin/` to manage catalog records and `http://127.0.0.1:8000/api/products` to read the public catalog. Without PostgreSQL environment variables, local development stores data in the ignored `backend/db.sqlite3` file. For PostgreSQL, set `POSTGRES_DB_HOST`, `POSTGRES_DB_NAME`, `POSTGRES_DB_USER`, `POSTGRES_DB_PASSWORD`, and optionally `POSTGRES_DB_PORT`; use a local-only password and keep environment files out of git.

Production proxy settings are not a deployment recipe. A TLS-terminating proxy must overwrite incoming `X-Forwarded-Proto` before `DJANGO_BEHIND_PROXY=1` is enabled; production deployment and proxy validation belong to issue #11.

## Tests

```bash
cd backend
python manage.py test --verbosity 2
python manage.py makemigrations --check --dry-run
```

The local SQLite run skips the row-lock concurrency and reconnect-persistence tests because SQLite does not implement `SELECT FOR UPDATE`. The pull-request workflow runs the complete suite against PostgreSQL 18.7, including those tests. Synthetic rows exist only in tests; production migrations do not seed catalog data.
