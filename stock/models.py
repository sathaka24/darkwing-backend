from decimal import Decimal
from django.conf import settings
from django.db import models
from django.db.models.functions import Lower
from django.db.models import Max

TWO = Decimal("0.01")   # money rounding helper (2 decimal places)

class StockItem(models.Model):
    # --- identity / search ---
    part_number = models.CharField(max_length=100, db_index=True, blank=True)   # ← blank allowed
    stock_number = models.PositiveIntegerField(unique=True, null=True, blank=True, editable=False)
    description = models.CharField(max_length=255)
    brand = models.CharField(max_length=100, blank=True)

    # --- physical ---
    unit_weight_grams = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)

    # --- purchase / sourcing (RMB -> LKR) ---
    purchaser = models.CharField(max_length=150, blank=True)
    purchase_price_rmb = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    rmb_lkr_rate = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True)
    purchase_price_lkr = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    # --- selling side ---
    selling_price_lkr = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
    )   # default / list price; the ACTUAL sold price lives on each invoice line

    # --- stock level ---
    quantity_on_hand = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal("0"))
    reorder_level = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal("0"))

    # --- housekeeping ---
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    avg_cost_lkr = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    

    class Meta:
        db_table = "stock_item"
        ordering = ["part_number", "id"]
        indexes = [
            models.Index(fields=["part_number"]),
            models.Index(fields=["is_active"]),
        ]
        constraints = [
            models.UniqueConstraint(
                Lower("part_number"), Lower("brand"),
                name="uq_stock_part_brand",
                condition=~models.Q(part_number=""),   # ← only enforce when a number is present
            ),
        ]

    def compute_purchase_price_lkr(self):
        if self.purchase_price_rmb is None or self.rmb_lkr_rate is None:
            return None
        return (self.purchase_price_rmb * self.rmb_lkr_rate).quantize(TWO)

    def save(self, *args, **kwargs):
        self.purchase_price_lkr = self.compute_purchase_price_lkr()
        super().save(*args, **kwargs)

    @property
    def model_list(self):
        return list(self.models.values_list("model", flat=True))

    @property
    def can_delete(self):
        return not self.movements.exists()

    @property
    def stock_code(self):
        return f"DW{self.stock_number:05d}" if self.stock_number else None

    @classmethod
    def peek_next_number(cls):
        """Read-only 'what would the next number be' — does not reserve anything."""
        return (cls.objects.aggregate(m=Max("stock_number"))["m"] or 0) + 1


class StockItemModel(models.Model):
    stock_item = models.ForeignKey(StockItem, on_delete=models.CASCADE, related_name="models")
    model = models.CharField(max_length=100)

    class Meta:
        db_table = "stock_item_model"
        ordering = ["model"]
        constraints = [
            models.UniqueConstraint(fields=["stock_item", "model"], name="uq_stock_item_model"),
        ]

class StockMovement(models.Model):
    class Reason(models.TextChoices):
        PURCHASE = "PURCHASE", "Purchase / received"
        SALE = "SALE", "Sold on invoice"
        EDIT_ADJUST = "EDIT_ADJUST", "Invoice edit adjustment"
        CANCEL_RESTOCK = "CANCEL_RESTOCK", "Invoice cancelled — restocked"
        MANUAL_ADJUST = "MANUAL_ADJUST", "Manual correction"

    stock_item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="movements", db_index=True)
    delta = models.DecimalField(max_digits=12, decimal_places=4)
    reason = models.CharField(max_length=20, choices=Reason.choices)
    balance_after = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)

    # price snapshot for this event (history). PURCHASE rows carry the first
    # three; SALE / EDIT_ADJUST rows carry unit_price_lkr.
    unit_price_rmb = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    rmb_lkr_rate = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True)
    unit_cost_lkr = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    unit_price_lkr = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    invoice_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    invoice_number = models.CharField(max_length=32, blank=True)

    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "stock_movement"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["invoice_id"]),
            models.Index(fields=["stock_item", "-created_at"]),
        ]