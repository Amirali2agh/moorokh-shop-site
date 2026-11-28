from django.urls import path

from . import views

urlpatterns = [
    path("products", views.product_list, name="product-list"),
    path("selection/quote", views.selection_quote, name="selection-quote"),
]
