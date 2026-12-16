from django.urls import path

from .views import StockListCreateView, StockDetailView, StockMovementView

urlpatterns = [
    path("", StockListCreateView.as_view(), name="stock_list_create"),
    path("<int:pk>/", StockDetailView.as_view(), name="stock_detail"),
    path("<int:pk>/movements/", StockMovementView.as_view(), name="stock_movements"),
]