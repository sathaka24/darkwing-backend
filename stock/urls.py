from django.urls import path

from .views import StockListCreateView, StockDetailView, StockMovementView, StockStatsView, StockNextCodeView

urlpatterns = [
    path("", StockListCreateView.as_view(), name="stock_list_create"),
    path("stats/", StockStatsView.as_view(), name="stock_stats"),
    path("<int:pk>/", StockDetailView.as_view(), name="stock_detail"),
    path("<int:pk>/movements/", StockMovementView.as_view(), name="stock_movements"),
    path("next-code/", StockNextCodeView.as_view(), name="stock-next-code"),
]