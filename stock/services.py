"""
stock/services.py — all stock write logic lives here; views stay thin.
Entry points called by the invoices app (inside the invoice's own
transaction.atomic()): sync_invoice_stock(), restock_invoice().
Primitive used by the stock views: record_movement().
"""

from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.db import connection
from django.db.models import Max

from .models import StockItem, StockMovement

_STOCK_NUMBER_LOCK = 42071  # any fixed int, unique to this purpose


QTY = Decimal("0.0001")
ZERO = Decimal("0")

_INVOICE_REASONS = [
    StockMovement.Reason.SALE,
    StockMovement.Reason.EDIT_ADJUST,
    StockMovement.Reason.CANCEL_RESTOCK,
]


class StockConflict(Exception):
    """Raised when a deduction would drive a part below zero and override is
    not set. Shaped to drop into the invoice 409 payload. Raising it inside
    transaction.atomic() rolls everything back."""

    def __init__(self, conflicts, preview):
        self.conflicts = conflicts
        self.preview = preview
        super().__init__("Not enough stock for one or more parts.")

class DuplicateStockCode(Exception):
    """A typed stock_code that's already taken."""
    def __init__(self, stock_number):
        self.stock_number = stock_number
        super().__init__(f"Stock code DW{stock_number:05d} is already in use.")

def record_movement(item, *, delta, reason, user=None,
                    invoice_id=None, invoice_number="", note="",
                    unit_price_rmb=None, rmb_lkr_rate=None,
                    unit_cost_lkr=None, unit_price_lkr=None):      # ← new kwargs
    delta = Decimal(delta).quantize(QTY)
    locked = StockItem.objects.select_for_update().get(pk=item.pk)
    new_balance = (locked.quantity_on_hand + delta).quantize(QTY)
    locked.quantity_on_hand = new_balance
    locked.save(update_fields=["quantity_on_hand", "updated_at"])
    return StockMovement.objects.create(
        stock_item=locked,
        delta=delta,
        reason=reason,
        balance_after=new_balance,
        invoice_id=invoice_id,
        invoice_number=invoice_number or "",
        note=note or "",
        created_by=user if (user and user.is_authenticated) else None,
        unit_price_rmb=unit_price_rmb,     # ← new
        rmb_lkr_rate=rmb_lkr_rate,         # ← new
        unit_cost_lkr=unit_cost_lkr,       # ← new
        unit_price_lkr=unit_price_lkr,     # ← new
    )


def _already_out(invoice_id):
    """How much stock this invoice currently holds, per item.
    {stock_item_id: Decimal qty_out} (positive = removed from stock)."""
    rows = (
        StockMovement.objects
        .filter(invoice_id=invoice_id, reason__in=_INVOICE_REASONS)
        .values("stock_item_id")
        .annotate(net=Sum("delta"))
    )
    return {r["stock_item_id"]: (-(r["net"] or ZERO)) for r in rows}


@transaction.atomic
def sync_invoice_stock(*, invoice_id, invoice_number, requirements,
                       prices=None, override=False, user=None):
    """Reconcile the ledger so the net stock removed for this invoice equals
    `requirements` ({stock_item_id: Decimal qty}). Posts the minimum delta per
    item. Raises StockConflict (rolls back) when a part would go negative and
    override is False."""
    prices = prices or {}
    requirements = {sid: Decimal(q).quantize(QTY) for sid, q in requirements.items()}
    already = _already_out(invoice_id)

    item_ids = set(requirements) | set(already)
    if not item_ids:
        return

    items = StockItem.objects.select_for_update().in_bulk(item_ids)

    conflicts = []
    preview_lines = []
    plan = []

    for sid in item_ids:
        item = items.get(sid)
        if item is None:
            continue
        target_out = requirements.get(sid, ZERO)
        current_out = already.get(sid, ZERO)
        adjust = (target_out - current_out).quantize(QTY)

        if adjust == ZERO:
            continue

        delta = (-adjust).quantize(QTY)
        available = item.quantity_on_hand

        if adjust > ZERO and available < adjust and not override:
            shortfall = (adjust - available).quantize(QTY)
            conflicts.append({
                "code": "INSUFFICIENT_STOCK",
                "severity": "danger",
                "part_number": item.part_number,
                "description": item.description,
                "available": str(available),
                "required": str(adjust),
                "shortfall": str(shortfall),
                "message": (
                    f"{item.part_number}: need {adjust} more but only "
                    f"{available} in stock (short by {shortfall})."
                ),
            })

        first = current_out == ZERO
        reason = (
            StockMovement.Reason.SALE if first and adjust > ZERO
            else StockMovement.Reason.EDIT_ADJUST
        )
        plan.append((item, delta, reason))
        preview_lines.append({
            "part_number": item.part_number,
            "before": str(current_out),
            "after": str(target_out),
            "on_hand": str(available),
        })

    if conflicts:
        raise StockConflict(conflicts, {"lines": preview_lines})

    for item, delta, reason in plan:
        record_movement(
            item, delta=delta, reason=reason, user=user,
            invoice_id=invoice_id, invoice_number=invoice_number,
            unit_price_lkr=(prices.get(item.id) if delta < ZERO else None),  # ← sale price
        )


@transaction.atomic
def restock_invoice(*, invoice_id, invoice_number, user=None):
    """Return everything this invoice holds back to stock (on cancellation)."""
    already = _already_out(invoice_id)
    if not already:
        return
    items = StockItem.objects.select_for_update().in_bulk(already.keys())
    for sid, out in already.items():
        item = items.get(sid)
        if item is None or out == ZERO:
            continue
        record_movement(
            item, delta=out, reason=StockMovement.Reason.CANCEL_RESTOCK,
            user=user, invoice_id=invoice_id, invoice_number=invoice_number,
            note="Invoice cancelled",
        )


# --- serialization helpers used by the views' to_dict responses ---

def item_to_dict(item, *, with_movements=False):
    data = {
        "id": item.id,
        "stock_number": item.stock_number,
        "stock_code": item.stock_code,
        "part_number": item.part_number,
        "description": item.description,
        "brand": item.brand,
        "models": item.model_list,
        "unit_weight_grams": _num(item.unit_weight_grams),
        "purchaser": item.purchaser,
        "purchase_price_rmb": _num(item.purchase_price_rmb),
        "rmb_lkr_rate": _num(item.rmb_lkr_rate),
        "purchase_price_lkr": _num(item.purchase_price_lkr),
        "selling_price_lkr": _num(item.selling_price_lkr),
        "quantity_on_hand": str(item.quantity_on_hand),
        "reorder_level": str(item.reorder_level),
        "low_stock": item.quantity_on_hand <= item.reorder_level,
        "is_active": item.is_active,
        "can_delete": item.can_delete,
        "notes": item.notes,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }
    if with_movements:
        data["movements"] = [movement_to_dict(m) for m in item.movements.all()[:50]]
    return data


def movement_to_dict(m):
    return {
        "id": m.id,
        "delta": str(m.delta),
        "reason": m.reason,
        "balance_after": _num(m.balance_after),
        "invoice_id": m.invoice_id,
        "invoice_number": m.invoice_number,
        "note": m.note,
        "created_by": (m.created_by.get_full_name() or m.created_by.username)
        if m.created_by else None,
        "created_at": m.created_at.isoformat() if m.created_at else None,
        "unit_price_rmb": _num(m.unit_price_rmb),
        "rmb_lkr_rate": _num(m.rmb_lkr_rate),
        "unit_cost_lkr": _num(m.unit_cost_lkr),
        "unit_price_lkr": _num(m.unit_price_lkr),
    }


def _num(value):
    return None if value is None else str(value)

def stock_stats(limit=8):
    """Dashboard rankings. Read-only aggregation over the ledger.
    'Sold' = units that left on invoices, net of cancellations."""
    sold_rows = (
        StockMovement.objects
        .filter(reason__in=_INVOICE_REASONS)
        .values("stock_item_id")
        .annotate(net=Sum("delta"))
    )
    sold = {r["stock_item_id"]: -(r["net"] or ZERO) for r in sold_rows}  # + = sold out

    active = list(StockItem.objects.filter(is_active=True))

    def base(i, metric):
        return {
            "id": i.id,
            "part_number": i.part_number,
            "description": i.description,
            "brand": i.brand,
            "metric": str(metric),
        }

    by_sold = sorted(active, key=lambda i: sold.get(i.id, ZERO))
    most_sold = [base(i, sold.get(i.id, ZERO))
                 for i in reversed(by_sold) if sold.get(i.id, ZERO) > 0][:limit]
    least_sold = [base(i, sold.get(i.id, ZERO)) for i in by_sold][:limit]

    by_stock = sorted(active, key=lambda i: i.quantity_on_hand)
    most_in_stock = [base(i, i.quantity_on_hand) for i in reversed(by_stock)][:limit]
    low_stock = [
        dict(base(i, i.quantity_on_hand),
             reorder_level=str(i.reorder_level),
             low_stock=(i.quantity_on_hand <= i.reorder_level))
        for i in by_stock
    ][:limit]

    return {
        "most_sold": most_sold,
        "least_sold": least_sold,
        "most_in_stock": most_in_stock,
        "low_stock": low_stock,
    }

def receive_stock(item, *, qty, user=None, unit_price_rmb=None,
                  rmb_lkr_rate=None, note=""):
    """Add stock via a PURCHASE movement and roll the weighted-average cost."""
    qty = Decimal(qty).quantize(QTY)
    unit_cost = None
    if unit_price_rmb is not None and rmb_lkr_rate is not None:
        unit_cost = (Decimal(unit_price_rmb) * Decimal(rmb_lkr_rate)).quantize(Decimal("0.01"))

    locked = StockItem.objects.select_for_update().get(pk=item.pk)
    old_qty = locked.quantity_on_hand

    # weighted average: only move it when this purchase has a known cost
    if unit_cost is not None and (old_qty + qty) > 0:
        old_avg = locked.avg_cost_lkr if locked.avg_cost_lkr is not None else unit_cost
        locked.avg_cost_lkr = (
            (old_qty * old_avg + qty * unit_cost) / (old_qty + qty)
        ).quantize(Decimal("0.01"))
        locked.save(update_fields=["avg_cost_lkr", "updated_at"])

    return record_movement(
        locked, delta=qty, reason=StockMovement.Reason.PURCHASE, user=user,
        note=note, unit_price_rmb=unit_price_rmb, rmb_lkr_rate=rmb_lkr_rate,
        unit_cost_lkr=unit_cost,
    )

def add_or_receive(*, part_number, brand, qty, user, rmb=None, rate=None,
                   defaults=None, note="", requested_number=None):
    """Top up an existing part (same part_number + brand) or create a new one."""
    part_number = (part_number or "").strip()
    existing = None
    if part_number:                      # blank number → always a new part
        existing = (StockItem.objects
                    .filter(part_number__iexact=part_number, brand__iexact=brand)
                    .first())
    created = existing is None
    if created:
        item = StockItem(part_number=part_number, brand=brand, **(defaults or {}))
        assign_stock_number(item, requested=requested_number)   # mint / honour DW code
        item.save()
    else:
        item = existing
        for k, v in (defaults or {}).items():
            if v not in (None, "") and k not in ("part_number", "brand", "description"):
                setattr(item, k, v)
        item.save()

    if qty and Decimal(qty) > 0:
        receive_stock(item, qty=qty, user=user, unit_price_rmb=rmb,
                      rmb_lkr_rate=rate,
                      note=note or ("Opening stock" if created else "Received"))
    return item, created


def assign_stock_number(item, requested=None):
    """Give `item` its DW number. Must run inside transaction.atomic().
    requested=None -> next MAX+1; otherwise honour the typed number
    (must be unique, else DuplicateStockCode)."""
    if item.stock_number is not None:
        return
    with connection.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", [_STOCK_NUMBER_LOCK])
    if requested is not None:
        if StockItem.objects.filter(stock_number=requested).exists():
            raise DuplicateStockCode(requested)
        item.stock_number = requested
    else:
        item.stock_number = (StockItem.objects.aggregate(m=Max("stock_number"))["m"] or 0) + 1