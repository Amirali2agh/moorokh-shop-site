from django.urls import path

from . import views

urlpatterns = [
    path("products", views.product_list, name="product-list"),
    path("cart/", views.cart_endpoint, name="cart-detail"),
    path("cart/items/", views.cart_add, name="cart-add"),
    path("cart/items/<slug:product_slug>/", views.cart_item, name="cart-item"),
    path("orders/", views.order_create, name="order-create"),
    path("orders/<str:code>/", views.order_detail, name="order-detail"),
]
