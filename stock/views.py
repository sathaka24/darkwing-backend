import json
from decimal import Decimal, InvalidOperation

from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.db import transaction
from django.db.models import Max  # if not already imported

from .models import StockItem, StockItemModel, StockMovement
from . import services

def _body(request):
    try:
        return json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise _Bad("Invalid JSON.")


class _Bad(Exception):
    def __init__(self, message, status=400):
        self.message = message
        self.status = status


def _err(exc):
    return JsonResponse({"error": exc.message}, status=exc.status)

def _dec(value, field, *, places="0.0001", allow_none=False):
    if value in (None, ""):
        if allow_none:
            return None
        raise _Bad(f"{field} is required.")
    try:
        return Decimal(str(value)).quantize(Decimal(places))
    except (InvalidOperation, ValueError):
        raise _Bad(f"{field} is not a valid number.")

def parse_stock_number(value):
    """ "DW00042" | "42" | 42  ->  42 ;  bad input -> None """
    s = str(value).strip().upper()
    if s.startswith("DW"):
        s = s[2:]
    s = s.lstrip("0") or "0"
    return int(s) if s.isdigit() else None

def _set_models(item, models_list):
    item.models.all().delete()
    seen = set()
    for raw in models_list or []:
        name = (raw or "").strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            StockItemModel.objects.create(stock_item=item, model=name)

@method_decorator(csrf_exempt, name="dispatch")
class StockListCreateView(View):

    def get(self, request):
        qs = StockItem.objects.all().prefetch_related("models")

        search = (request.GET.get("search") or "").strip()
        if search:
            from django.db.models import Q
            qs = qs.filter(
                Q(part_number__icontains=search)
                | Q(description__icontains=search)
                | Q(brand__icontains=search)
                | Q(models__model__icontains=search)
            ).distinct()

        model = (request.GET.get("model") or "").strip()
        if model:
            qs = qs.filter(models__model__icontains=model).distinct()

        active = request.GET.get("active")
        if active in ("1", "true", "True"):
            qs = qs.filter(is_active=True)
        elif active in ("0", "false", "False"):
            qs = qs.filter(is_active=False)

        return JsonResponse({"stock": [services.item_to_dict(i) for i in qs]})

    def post(self, request):
        try:
            data = _body(request)

            part_number = (data.get("part_number") or "").strip()
            description = (data.get("description") or "").strip()
            if not part_number:
                raise _Bad("part_number is required.")
            if not description:
                raise _Bad("description is required.")

            brand = (data.get("brand") or "").strip()

            # optional typed DW code — only applied when a NEW part is created
            requested_number = None
            raw_code = data.get("stock_code")
            if raw_code in (None, ""):
                raw_code = data.get("stock_number")
            if raw_code not in (None, ""):
                requested_number = parse_stock_number(raw_code)
                if requested_number is None or requested_number <= 0:
                    raise _Bad("stock_code must be a positive code like DW00042.")

            weight  = _dec(data.get("unit_weight_grams"), "unit_weight_grams", places="0.001", allow_none=True)
            rmb     = _dec(data.get("purchase_price_rmb"), "purchase_price_rmb", places="0.01", allow_none=True)
            rate    = _dec(data.get("rmb_lkr_rate"), "rmb_lkr_rate", places="0.0001", allow_none=True)
            selling = _dec(data.get("selling_price_lkr"), "selling_price_lkr", places="0.01", allow_none=True)
            reorder = _dec(data.get("reorder_level"), "reorder_level", allow_none=True)
            opening = _dec(data.get("opening_quantity"), "opening_quantity", allow_none=True) or Decimal("0")

            defaults = {
                "description": description,
                "unit_weight_grams": weight,
                "purchaser": (data.get("purchaser") or "").strip() or None,
                "purchase_price_rmb": rmb,
                "rmb_lkr_rate": rate,
                "reorder_level": reorder,
                "selling_price_lkr": selling,
                "notes": (data.get("notes") or "").strip() or None,
            }
            defaults = {k: v for k, v in defaults.items() if v is not None}

            with transaction.atomic():
                item, created = services.add_or_receive(
                    part_number=part_number,
                    brand=brand,
                    qty=opening,
                    rmb=rmb,
                    rate=rate,
                    user=request.user,
                    defaults=defaults,
                    requested_number=requested_number,   # ← new
                )
                if created:
                    _set_models(item, data.get("models"))

            item.refresh_from_db()
            return JsonResponse(services.item_to_dict(item), status=201 if created else 200)

        except services.DuplicateStockCode as e:
            return JsonResponse({"error": str(e), "field": "stock_code"}, status=409)
        except _Bad as e:
            return _err(e)
        
@method_decorator(csrf_exempt, name="dispatch")
class StockDetailView(View):

    def get(self, request, pk):
        item = get_object_or_404(StockItem, pk=pk)
        return JsonResponse(services.item_to_dict(item, with_movements=True))

    def patch(self, request, pk):
        item = get_object_or_404(StockItem, pk=pk)
        try:
            data = _body(request)
            with transaction.atomic():
                if "part_number" in data:
                    item.part_number = (data.get("part_number") or "").strip()
                if "description" in data:
                    desc = (data.get("description") or "").strip()
                    if not desc:
                        raise _Bad("description cannot be blank.")
                    item.description = desc
                if "brand" in data:
                    item.brand = (data.get("brand") or "").strip()
                if "selling_price_lkr" in data:
                    item.selling_price_lkr = _dec(
                        data.get("selling_price_lkr"), "selling_price_lkr",
                        places="0.01", allow_none=True)
                # … purchaser / unit_weight_grams / purchase_price_rmb /
                #    rmb_lkr_rate / reorder_level / is_active / notes …
                item.save()

                if "models" in data:
                    _set_models(item, data.get("models"))

            item.refresh_from_db()
            return JsonResponse(services.item_to_dict(item))
        except _Bad as e:
            return _err(e)

    def delete(self, request, pk):
        item = get_object_or_404(StockItem, pk=pk)
        if not item.can_delete:
            return JsonResponse(
                {"error": "This part has stock history and can't be deleted. "
                          "Set is_active=false to retire it instead.",
                 "can_delete": False},
                status=409,
            )
        item.delete()
        return JsonResponse({"deleted": True})


@method_decorator(csrf_exempt, name="dispatch")
class StockMovementView(View):

    def get(self, request, pk):
        item = get_object_or_404(StockItem, pk=pk)
        rows = item.movements.all()[:200]
        return JsonResponse({"movements": [services.movement_to_dict(m) for m in rows]})

    def post(self, request, pk):
        item = get_object_or_404(StockItem, pk=pk)
        try:
            data = _body(request)
            kind = (data.get("kind") or "PURCHASE").upper()
            delta = _dec(data.get("delta"), "delta")
            if delta == 0:
                raise _Bad("delta must be non-zero.")
            reason = (
                StockMovement.Reason.PURCHASE if kind == "PURCHASE"
                else StockMovement.Reason.MANUAL_ADJUST
            )
            if reason == StockMovement.Reason.MANUAL_ADJUST and \
                    (item.quantity_on_hand + delta) < 0:
                raise _Bad("Adjustment would make stock negative.")

            with transaction.atomic():
                if kind == "PURCHASE":
                    if "purchaser" in data:
                        item.purchaser = (data.get("purchaser") or "").strip()
                    if "purchase_price_rmb" in data:
                        item.purchase_price_rmb = _dec(data.get("purchase_price_rmb"),
                                                       "purchase_price_rmb", places="0.01", allow_none=True)
                    if "rmb_lkr_rate" in data:
                        item.rmb_lkr_rate = _dec(data.get("rmb_lkr_rate"),
                                                 "rmb_lkr_rate", places="0.0001", allow_none=True)
                    item.save()  # recomputes purchase_price_lkr
                    services.record_movement(
                        item, delta=delta, reason=reason, user=request.user,
                        note=(data.get("note") or "").strip(),
                        unit_price_rmb=item.purchase_price_rmb,
                        rmb_lkr_rate=item.rmb_lkr_rate,
                        unit_cost_lkr=item.purchase_price_lkr,
                    )
                else:
                    services.record_movement(
                        item, delta=delta, reason=reason, user=request.user,
                        note=(data.get("note") or "").strip(),
                    )
            item.refresh_from_db()
            return JsonResponse(services.item_to_dict(item, with_movements=True), status=201)
        except _Bad as e:
            return _err(e)

class StockStatsView(View):
    def get(self, request):
        try:
            limit = int(request.GET.get("limit", 8) or 8)
        except (TypeError, ValueError):
            limit = 8
        return JsonResponse(services.stock_stats(limit=max(1, min(limit, 50))))

class StockNextCodeView(View):
    def get(self, request):
        n = (StockItem.objects.aggregate(m=Max("stock_number"))["m"] or 0) + 1
        return JsonResponse({"stock_number": n, "stock_code": f"DW{n:05d}"})
