import json
from decimal import Decimal, InvalidOperation
from stock import services as stock_services
from stock.services import StockConflict

from django.http import JsonResponse
from django.views import View
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Invoice, InvoiceItem, Payment, InvoiceCounter, CompanyConfig, InvoiceEdit
from customers.models import Customer

# To disable the CRFS token checking. cuz we proviod our own token 
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt


# ---------------------------------------------------------------------------
# helper — turn one Invoice (with its items, payments, computed flags)
# into the dict the frontend / document engine expects.
# money is sent as strings to keep the exact decimal precision.
# ---------------------------------------------------------------------------
def invoice_to_dict(invoice, full=False):

    data = {
        'id': invoice.id,
        'invoice_number': invoice.invoice_number,
        'customer': {
            'id': invoice.customer.id,
            'customer_code': invoice.customer.customer_code,
            'name': invoice.customer.name,
            'mobile': invoice.customer.mobile,
            'email': invoice.customer.email,
        },
        'created_by': invoice.created_by.get_full_name() or invoice.created_by.username,
        'status': invoice.status,
        'issue_date': invoice.issue_date.isoformat(),
        'warranty_stamp': invoice.warranty_stamp,
        'grand_total': str(invoice.grand_total),

        # live @property values, computed from the frozen rows + payments
        'amount_paid': str(invoice.amount_paid),
        'balance_due': str(invoice.balance_due),
        # invoice_to_dict
        'has_seal': invoice.has_seal,
        # editable until it is fully paid; PAID / CANCELLED are final
        'can_edit': invoice.can_edit,
    }

    # the detail view needs the whole picture; the list view stays lean
    if full:
        data['notes'] = invoice.notes
        data['cancelled_at'] = invoice.cancelled_at.isoformat() if invoice.cancelled_at else None

        data['items'] = [
            {
                'position': item.position,
                'description': item.description,
                'model': item.model,
                'part_number': item.part_number,
                'brand': item.brand,
                'quantity': str(item.quantity),
                'unit_price': str(item.unit_price),
                'discount_percent': str(item.discount_percent),
                'warranty': item.warranty,
                'line_total': str(item.line_total),
            }
            for item in invoice.items.all().order_by('position')
        ]

        data['payments'] = [
            {
                'id': p.id,
                'kind': p.kind,
                'amount': str(p.amount),
                'paid_at': p.paid_at.isoformat(),
                'recorded_by': (
                    (p.recorded_by.get_full_name() or p.recorded_by.username)
                    if p.recorded_by else None
                ),
            }
            # select_related: fetch the users in the SAME query,
            # instead of one extra query per payment
            for p in invoice.payments.select_related('recorded_by').order_by('paid_at')
        ]

        # the flags the PDF engine renders on
        data['show_paid_stamp'] = invoice.show_paid_stamp
        data['paid_date'] = invoice.paid_date.isoformat() if invoice.paid_date else None
        data['show_warranty_stamp'] = invoice.show_warranty_stamp
        data['show_term_4'] = invoice.show_term_4

        cfg = invoice.company_config
        data['company'] = {
            'email': cfg.company_email,
            'phone': cfg.company_phone,
            'terms_and_conditions': cfg.terms_and_conditions,
            'bank_details': cfg.bank_details,
        }
        data['customer_snapshot'] = {
            'name': invoice.customer_name,
            'mobile': invoice.customer_mobile,
        }
        data['signed_by'] = (
        invoice.signed_by.get_full_name() or invoice.signed_by.username
        if invoice.signed_by else None
        )

        data['signature_image'] = invoice.signature_image or None 

                # --- the edit history (append-only, newest first) ----------------
        edits = list(invoice.edits.select_related('edited_by')[:25])
        data['edit_count'] = len(edits)
        data['edits'] = [
            {
                'id': e.id,
                'edited_by': (
                    (e.edited_by.get_full_name() or e.edited_by.username)
                    if e.edited_by else None
                ),
                'edited_at': e.edited_at.isoformat(),
                'total_before': str(e.total_before),
                'total_after': str(e.total_after),
                'amount_paid': str(e.amount_paid),
                'status_before': e.status_before,
                'status_after': e.status_after,
                'overridden': e.overridden,
                'fields': e.changed_fields,
            }
            for e in edits
        ]

    return data


# ---------------------------------------------------------------------------
# small helper to safely turn a value into Decimal
# ---------------------------------------------------------------------------
def to_decimal(value, field_name):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f'{field_name} is not a valid number')

# ---------------------------------------------------------------------------
# small helper — read + check the optional signature on a new invoice.
# Returns (signed_by_id, signature_image). Unsigned → (None, '').
# Raises ValueError (→ 400) or PermissionError (→ 403) on bad input.
# ---------------------------------------------------------------------------
MAX_SIGNATURE_LENGTH = 300_000          # ~220 KB image; real ones are ~50-70 KB
SIGNATURE_PREFIX = 'data:image/png;base64,'


def read_signature(data, user):
    signed_by = data.get('signed_by')
    image = data.get('signature_image') or ''

    # nothing sent → a real, stored "unsigned" invoice
    if not signed_by and not image:
        return None, ''

    # one without the other makes no sense
    if not signed_by or not image:
        raise ValueError('signed_by and signature_image must be sent together')

    # you can only sign as yourself
    try:
        signed_by = int(signed_by)
    except (TypeError, ValueError):
        raise ValueError('signed_by must be a user id')
    if signed_by != user.id:
        raise PermissionError('You can only sign invoices as yourself')

    # must be a PNG data URL of a sane size
    if not image.startswith(SIGNATURE_PREFIX):
        raise ValueError('signature_image must be a PNG data URL')
    if len(image) > MAX_SIGNATURE_LENGTH:
        raise ValueError('signature_image is too large')

    return signed_by, image

def read_company_override(data):
    raw = data.get('company')
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError('company must be an object')
    terms = raw.get('terms_and_conditions', [])
    if not isinstance(terms, list) or not all(isinstance(t, str) and t.strip() for t in terms):
        raise ValueError('terms_and_conditions must be a list of non-empty strings')
    bank = raw.get('bank_details', {})
    if not isinstance(bank, dict):
        raise ValueError('bank_details must be an object')
    return {
        'terms_and_conditions': [t.strip() for t in terms],
        'bank_details': {k: str(bank.get(k, '')).strip() for k in ('name', 'account_no', 'bank', 'branch')},
    }

# ===========================================================================
# EDITING AN ISSUED INVOICE (until it is fully paid)
# ===========================================================================
#
# An invoice used to be frozen the moment it was issued. It is now frozen when
# it is fully PAID: until then the items and the warranty can be corrected.
# Everything below exists to make that safe:
#
#   ApiProblem        raise, never return, once the transaction has written
#                     something — a plain `return` inside atomic() COMMITS.
#   build_items       re-create the line rows and re-freeze the totals
#   detect_conflicts  what the user must confirm when money is already in
#
# ---------------------------------------------------------------------------


class ApiProblem(Exception):

    # A clean HTTP answer raised from inside a transaction.
    #
    # This matters: returning a JsonResponse from inside `with
    # transaction.atomic():` ends the block NORMALLY, so everything written
    # so far is COMMITTED. Raising rolls it back. Every refusal after the
    # first write — including the 409 that asks the user to override — has to
    # travel as an exception, or a rejected edit would be half-applied.

    def __init__(self, message, status=400, extra=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra or {}

    def response(self):
        return JsonResponse({'error': self.message, **self.extra}, status=self.status)


def seal_label(has_seal, signature_image):
    """The three approval-box states, as one readable word for the audit log."""
    if not has_seal:
        return 'NONE'
    return 'SIGNED' if signature_image else 'SEAL'


def item_snapshot(invoice):
    """The invoice's line rows as plain JSON — used for the before/after diff."""
    return [
        {
            'position': i.position,
            'description': i.description,
            'model': i.model,
            'part_number': i.part_number,
            'brand': i.brand,
            'quantity': str(i.quantity),
            'unit_price': str(i.unit_price),
            'discount_percent': str(i.discount_percent),
            'warranty': i.warranty,
            'line_total': str(i.line_total),
        }
        for i in invoice.items.all().order_by('position')
    ]


def build_items(invoice, raw_items):

    # Create this invoice's line rows from the request payload and return the
    # new grand total. Each line_total is re-frozen with the SAME model helper
    # the create path uses, so an edited invoice adds up exactly like a new one.
    # Raises ApiProblem (→ 400) on anything that isn't a sane number.

    grand_total = Decimal('0.00')

    for index, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            raise ApiProblem(f'Item {index + 1} is not an object')

        description = str(raw.get('description', '')).strip()
        if not description:
            raise ApiProblem(f'Item {index + 1} needs a description')

        warranty = raw.get('warranty', 'NONE') or 'NONE'
        if warranty not in Invoice.Warranty.values:
            raise ApiProblem(f'Item {index + 1}: {warranty!r} is not a valid warranty')

        try:
            quantity = to_decimal(raw.get('quantity', 0), 'quantity')
            unit_price = to_decimal(raw.get('unit_price', 0), 'unit_price')
            discount = to_decimal(raw.get('discount_percent', 0) or 0, 'discount_percent')
        except ValueError as e:
            raise ApiProblem(f'Item {index + 1}: {e}')

        if quantity <= 0:
            raise ApiProblem(f'Item {index + 1}: quantity must be greater than zero')
        if unit_price < 0:
            raise ApiProblem(f'Item {index + 1}: unit price cannot be negative')
        if not (Decimal('0') <= discount <= Decimal('100')):
            raise ApiProblem(f'Item {index + 1}: discount must be between 0 and 100')

        item = InvoiceItem(
            invoice=invoice,
            position=index,
            description=description,
            model=str(raw.get('model', '') or '').strip(),
            part_number=str(raw.get('part_number', '') or '').strip(),
            brand=str(raw.get('brand', '') or '').strip(),
            quantity=quantity,
            unit_price=unit_price,
            discount_percent=discount,
            warranty=warranty,
            stock_item_id=raw.get('stock_item'),
        )
        item.line_total = item.compute_line_total()   # re-freeze it
        item.save()
        grand_total += item.line_total

    return grand_total


def derive_status(paid, grand_total):

    # The status an invoice should have, read from the payment rows alone.
    # Payments are never touched by an edit, so after the total moves this is
    # the only thing that decides whether it is still owed, part paid or done.

    if paid <= 0:
        return Invoice.Status.ISSUED
    if paid >= grand_total:
        return Invoice.Status.PAID
    return Invoice.Status.PARTIALLY_PAID


def detect_conflicts(old_total, new_total, paid):

    # What the user has to be warned about before the edit is saved.
    #
    # No money in yet, or the total didn't move → nothing to warn about, the
    # edit just saves. Money in AND the total moved → exactly one conflict,
    # the most serious one that applies:
    #
    #   OVERPAID      the new total is below what has already been received
    #   BECOMES_PAID  the new total equals it, so saving also FREEZES it
    #   BALANCE_CHANGED  the balance the customer was told has changed

    if paid <= 0 or new_total == old_total:
        return []

    if new_total < paid:
        return [{
            'code': 'OVERPAID',
            'severity': 'danger',
            'message': (
                f'The new total (LKR {new_total:,.2f}) is less than the '
                f'LKR {paid:,.2f} already received. The customer would be '
                f'overpaid by LKR {paid - new_total:,.2f}, and the invoice '
                f'becomes PAID — which also freezes it for good.'
            ),
        }]

    if new_total == paid:
        return [{
            'code': 'BECOMES_PAID',
            'severity': 'danger',
            'message': (
                f'The new total exactly matches the LKR {paid:,.2f} already '
                f'received, so saving this marks the invoice PAID. A paid '
                f'invoice is frozen — you will not be able to edit it again.'
            ),
        }]

    return [{
        'code': 'BALANCE_CHANGED',
        'severity': 'warning',
        'message': (
            f'LKR {paid:,.2f} has already been received on this invoice. '
            f'The balance due changes from LKR {old_total - paid:,.2f} to '
            f'LKR {new_total - paid:,.2f}.'
        ),
    }]

def build_stock_requirements(invoice):
    req, prices = {}, {}
    for item in invoice.items.all():
        if item.stock_item_id:
            req[item.stock_item_id] = req.get(item.stock_item_id, Decimal("0")) + item.quantity
            prices[item.stock_item_id] = item.unit_price   # sold unit price (LKR)
    return req, prices

@method_decorator(csrf_exempt, name='dispatch')
class InvoiceListCreateView(View):

    # GET  /api/invoices/?status=&search=
    # POST /api/invoices/
    #
    # List the tracking table, or create a brand-new invoice.

    def get(self, request):

        # The filterable list behind the All Invoices tab.
        # ?status= buckets the tracking table, ?search= matches
        # invoice number or customer name.
        status = request.GET.get('status', '')
        search = request.GET.get('search', '')

        invoices = Invoice.objects.select_related('customer', 'created_by', 'company_config')

        if status:
            invoices = invoices.filter(status=status)

        if search:
            invoices = invoices.filter(
                Q(invoice_number__icontains=search) |
                Q(customer__name__icontains=search)
            )

        invoices = invoices.order_by('-id')

        data = [invoice_to_dict(inv) for inv in invoices]
        return JsonResponse({'invoices': data})

    def post(self, request):

        # Create the invoice + its items + any advance, all in ONE
        # transaction. The number, line totals and grand total are
        # computed here on the server and frozen.
        # Body: {customer, series, warranty_stamp?, notes?,
        #        items: [...], advance?: {amount, paid_at?}}

        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        customer_id = data.get('customer')
        series = data.get('series', '')
        items = data.get('items', [])

        # ---- validate the basics before we touch the database ----
        if not customer_id:
            return JsonResponse({'error': 'Customer is required'}, status=400)

        if series not in ('H', 'E'):
            return JsonResponse({'error': 'Series must be H or E'}, status=400)

        if not items:
            return JsonResponse({'error': 'At least one item is required'}, status=400)

        # customer must exist
        try:
            customer = Customer.objects.get(id=customer_id)
        except Customer.DoesNotExist:
            return JsonResponse({'error': 'Customer not found'}, status=404)

        config = CompanyConfig.current()
        if config is None:
            return JsonResponse({'error': 'Company config not set up'}, status=400)

        # check the optional signature before touching the database
        try:
            signed_by_id, signature_image = read_signature(data, request.user)
        except PermissionError as e:
            return JsonResponse({'error': str(e)}, status=403)
        except ValueError as e:
            return JsonResponse({'error': str(e)}, status=400)
        # ---- everything below runs atomically ----
        # if anything raises, the whole invoice (and its number) rolls back,
        # so the counter never leaves a gap.

        # create view, after read_signature(...)
        has_seal = data.get('has_seal', True) is not False
        if not has_seal:
            signed_by_id, signature_image = None, ''
        # …and pass has_seal=has_seal to Invoice.objects.create(...)
        try:
            override = read_company_override(data)
        except ValueError as e:
            return JsonResponse({'error': str(e)}, status=400)
        
        try:
            with transaction.atomic():

                # ask the counter for the next gap-free number (locks the row)
                year = timezone.localdate().year
                number = InvoiceCounter.next_number(series, year)
                
                # create the header first with a placeholder total of 0;
                # we fill grand_total once the items are summed.

                if override:
                    config = CompanyConfig.get_or_publish(
                        company_email=config.company_email,     # contact stays the company's
                        company_phone=config.company_phone,
                        terms_and_conditions=override['terms_and_conditions'],
                        bank_details=override['bank_details'],
                        make_current=False,                     # this invoice only
                    )

                invoice = Invoice.objects.create(
                    invoice_number=number,
                    customer=customer,
                    created_by=request.user,
                    status=Invoice.Status.ISSUED,
                    warranty_stamp=data.get('warranty_stamp', 'NONE'),
                    notes=data.get('notes', ''),
                    grand_total=Decimal('0.00'),
                    company_config=config,                        # ← pointer only
                    customer_name=customer.name,
                    customer_mobile=customer.mobile,
                    signed_by_id=signed_by_id,
                    signature_image=signature_image,
                )

                # build each line item, let the model freeze its line_total,
                # and accumulate the grand total as we go.
                grand_total = Decimal('0.00')

                for index, raw in enumerate(items):
                    item = InvoiceItem(
                        invoice=invoice,
                        position=index,
                        description=raw.get('description', ''),
                        model=raw.get('model', ''),
                        part_number=raw.get('part_number', ''),
                        brand=raw.get('brand', ''),
                        quantity=to_decimal(raw.get('quantity', 0), 'quantity'),
                        unit_price=to_decimal(raw.get('unit_price', 0), 'unit_price'),
                        discount_percent=to_decimal(raw.get('discount_percent', 0), 'discount_percent'),
                        warranty=raw.get('warranty', 'NONE'),
                        stock_item_id=raw.get('stock_item'),
                    )
                    item.line_total = item.compute_line_total()   # freeze it
                    item.save()
                    grand_total += item.line_total

                # now stamp the frozen grand total on the header
                invoice.grand_total = grand_total

                # ---- optional advance payment ----
                advance = data.get('advance')
                if advance:
                    amount = to_decimal(advance.get('amount', 0), 'advance amount')

                    if amount < 0:
                        raise ValueError('advance amount cannot be negative')
                    if amount > grand_total:
                        raise ValueError(
                            f'Advance (LKR {amount:,.2f}) is more than the '
                            f'invoice total (LKR {grand_total:,.2f})'
                        )

                    if amount > 0:
                        Payment.objects.create(
                            invoice=invoice,
                            kind=Payment.Kind.ADVANCE,
                            amount=amount,
                            paid_at=advance.get('paid_at') or timezone.now(),
                            recorded_by=request.user,
                        )
                        # a partial payment moves it out of plain ISSUED
                        if amount < grand_total:
                            invoice.status = Invoice.Status.PARTIALLY_PAID
                        else:
                            invoice.status = Invoice.Status.PAID

                # ---- deduct stock for the issued invoice ----
                req, prices = build_stock_requirements(invoice)
                stock_services.sync_invoice_stock(
                    invoice_id=invoice.id, invoice_number=invoice.invoice_number,
                    requirements=req, prices=prices,
                    override=bool(data.get("override")), user=request.user,
                )
                invoice.save()

        except ValueError as e:
            # bad number somewhere in the items / advance → clean 400,
            # and the atomic block already rolled everything back.
            return JsonResponse({'error': str(e)}, status=400)
        except StockConflict as sc:
            # not enough stock and no override → clean 409, fully rolled back
            return JsonResponse({
                'error': 'Not enough stock for one or more parts.',
                'needs_override': True,
                'conflicts': sc.conflicts,
                'preview': sc.preview,
            }, status=409)

        return JsonResponse(invoice_to_dict(invoice, full=True), status=201)

@method_decorator(csrf_exempt, name='dispatch')
class InvoiceDetailView(View):

    # GET   /api/invoices/<int:pk>/
    #
    # Everything the document engine needs in one call: header,
    # items, payments, and the computed render flags.
    #
    # PATCH /api/invoices/<int:pk>/
    #
    # Edit an invoice that is NOT yet fully paid. Items and the warranty are
    # the point of it; the number, series, issue date, who created it and the
    # payment rows are never touched. Totals are recomputed and re-frozen,
    # the status is re-derived from the payments, and the whole thing is
    # written to the invoice_edit audit trail.
    #
    # Body (every key optional — send only what changed):
    #   {items: [...], warranty_stamp, notes, customer,
    #    has_seal, signed_by, signature_image, company: {...},
    #    override: true}
    #
    # 409 + {needs_override: true, conflicts: [...], preview: {...}} means the
    # edit clashes with money already received: show it, and send the same
    # body again with override: true if the user accepts. NOTHING is saved on
    # a 409 — the transaction is rolled back.

    def get(self, request, pk):
        try:
            invoice = Invoice.objects.select_related('customer', 'created_by', 'signed_by', 'company_config').get(id=pk)
        except Invoice.DoesNotExist:
            return JsonResponse({'error': 'Invoice not found'}, status=404)

        return JsonResponse(invoice_to_dict(invoice, full=True))

    def patch(self, request, pk):
        try:
            data = json.loads(request.body) if request.body else {}
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        if not isinstance(data, dict):
            return JsonResponse({'error': 'Body must be a JSON object'}, status=400)

        try:
            with transaction.atomic():
                invoice = self._apply_edit(request, pk, data)
        except ApiProblem as problem:
            # rolled back by the raise — a refused edit leaves no trace
            return problem.response()

        return JsonResponse(invoice_to_dict(invoice, full=True))

    # -- the whole edit, inside the caller's transaction --------------------
    def _apply_edit(self, request, pk, data):
        override = data.get('override') is True

        try:
            invoice = (
                Invoice.objects
                .select_for_update(of=('self',))            # row lock: a payment landing at
                .select_related(                # the same moment waits for us
                    'customer', 'created_by', 'signed_by', 'company_config'
                )
                .get(id=pk)
            )
        except Invoice.DoesNotExist:
            raise ApiProblem('Invoice not found', 404)

        # ---- the freeze rule -------------------------------------------
        if invoice.status == Invoice.Status.CANCELLED:
            raise ApiProblem(
                'This invoice is cancelled — it can no longer be edited.', 409
            )
        if invoice.status == Invoice.Status.PAID:
            raise ApiProblem(
                'This invoice is fully paid and frozen. To change it now, cancel '
                'it and issue a new one.', 409
            )

        old_status = invoice.status
        old_total = invoice.grand_total
        paid = invoice.amount_paid               # read UNDER the lock
        items_before = item_snapshot(invoice)
        changes = {}

        # ---- customer (also re-snapshots the printed name & mobile) ----
        if data.get('customer'):
            try:
                new_customer = Customer.objects.get(id=data['customer'])
            except (Customer.DoesNotExist, ValueError, TypeError):
                raise ApiProblem('Customer not found', 404)
            if new_customer.id != invoice.customer_id:
                changes['customer'] = {
                    'before': invoice.customer_name,
                    'after': new_customer.name,
                }
                invoice.customer = new_customer
                invoice.customer_name = new_customer.name
                invoice.customer_mobile = new_customer.mobile

        # ---- warranty stamp --------------------------------------------
        if 'warranty_stamp' in data:
            stamp = data.get('warranty_stamp') or 'NONE'
            if stamp not in Invoice.Warranty.values:
                raise ApiProblem(f'{stamp!r} is not a valid warranty stamp')
            if stamp != invoice.warranty_stamp:
                changes['warranty_stamp'] = {
                    'before': invoice.warranty_stamp, 'after': stamp
                }
                invoice.warranty_stamp = stamp

        # ---- internal note ---------------------------------------------
        if 'notes' in data:
            notes = str(data.get('notes') or '')
            if notes != invoice.notes:
                changes['notes'] = {'before': invoice.notes, 'after': notes}
                invoice.notes = notes

        # ---- approval box: no seal / seal / seal + signature -----------
        if 'has_seal' in data or 'signed_by' in data or 'signature_image' in data:
            try:
                signed_by_id, signature_image = read_signature(data, request.user)
            except PermissionError as e:
                raise ApiProblem(str(e), 403)
            except ValueError as e:
                raise ApiProblem(str(e))

            has_seal = data.get('has_seal', invoice.has_seal) is not False
            if not has_seal:
                signed_by_id, signature_image = None, ''

            before = seal_label(invoice.has_seal, invoice.signature_image)
            after = seal_label(has_seal, signature_image)
            if (before != after) or signed_by_id != invoice.signed_by_id:
                changes['seal'] = {'before': before, 'after': after}

            invoice.has_seal = has_seal
            invoice.signed_by_id = signed_by_id
            invoice.signature_image = signature_image

        # ---- terms & bank for THIS invoice -----------------------------
        # CompanyConfig rows are immutable and de-duplicated, so pinning a
        # different version here cannot disturb any other invoice.
        try:
            company_override = read_company_override(data)
        except ValueError as e:
            raise ApiProblem(str(e))

        if company_override is not None:
            base = invoice.company_config
            version = CompanyConfig.get_or_publish(
                company_email=base.company_email,
                company_phone=base.company_phone,
                terms_and_conditions=company_override['terms_and_conditions'],
                bank_details=company_override['bank_details'],
                make_current=False,              # this invoice only
            )
            if version.id != invoice.company_config_id:
                changes['company_config'] = {
                    'before': invoice.company_config_id, 'after': version.id
                }
                invoice.company_config = version

        # ---- items: rewrite the rows, re-freeze the totals -------------
        new_total = old_total
        if 'items' in data:
            raw_items = data.get('items') or []
            if not isinstance(raw_items, list) or not raw_items:
                raise ApiProblem('At least one item is required')

            invoice.items.all().delete()                  # rolled back on any raise
            new_total = build_items(invoice, raw_items)
            invoice.grand_total = new_total

            items_after = item_snapshot(invoice)
            if items_after != items_before:
                changes['items'] = {'before': items_before, 'after': items_after}

        # ---- status, straight from the untouched payment rows ----------
        new_status = derive_status(paid, new_total)

        # ---- anything to warn about before we commit? ------------------
        conflicts = detect_conflicts(old_total, new_total, paid)
        preview = {
            'invoice_number': invoice.invoice_number,
            'grand_total_before': str(old_total),
            'grand_total_after': str(new_total),
            'amount_paid': str(paid),
            'balance_due_before': str(old_total - paid),
            'balance_due_after': str(new_total - paid),
            'overpaid_by': str(max(paid - new_total, Decimal('0.00'))),
            'status_before': old_status,
            'status_after': new_status,
            'freezes': new_status == Invoice.Status.PAID,
        }

        if conflicts and not override:
            raise ApiProblem(
                'These changes affect money already received on this invoice.',
                409,
                {'needs_override': True, 'conflicts': conflicts, 'preview': preview},
            )

        # ---- reconcile stock to the NEW line quantities ----------------
        # runs on the rebuilt items; a shortfall rolls the whole edit back
        try:
            stock_req, stock_prices = build_stock_requirements(invoice)
            stock_services.sync_invoice_stock(
                invoice_id=invoice.id, invoice_number=invoice.invoice_number,
                requirements=stock_req, prices=stock_prices,
                override=override, user=request.user,
            )
        except StockConflict as sc:
            raise ApiProblem(
                'Not enough stock for one or more parts.', 409,
                {'needs_override': True, 'conflicts': sc.conflicts, 'preview': sc.preview},
            )

        # nothing actually changed → don't write an audit row for a no-op
        if not changes:
            return invoice

        invoice.status = new_status
        invoice.save()

        InvoiceEdit.objects.create(
            invoice=invoice,
            edited_by=(
                request.user
                if getattr(request.user, 'is_authenticated', False) else None
            ),
            total_before=old_total,
            total_after=new_total,
            amount_paid=paid,
            status_before=old_status,
            status_after=new_status,
            conflicts=conflicts,
            overridden=bool(conflicts and override),
            changes=changes,
        )

        return invoice


@method_decorator(csrf_exempt, name='dispatch')
class PaymentCreateView(View):

    # POST /api/invoices/<int:pk>/payments/
    #
    # Append ONE payment row (advance or balance) with its own
    # timestamp. The invoice body is never touched — money is rows,
    # not fields. Recomputes status from the running balance.
    #
    # The invoice row is LOCKED while we check the balance and insert,
    # so two users paying the same invoice at once can't overpay it:
    # the second request waits, then sees the new balance.

    def post(self, request, pk):
        # ---- 1. validate the body first (no database work yet) ----
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        kind = data.get('kind', '')
        if kind not in ('ADVANCE', 'BALANCE'):
            return JsonResponse({'error': 'kind must be ADVANCE or BALANCE'}, status=400)

        try:
            amount = to_decimal(data.get('amount', 0), 'amount')
        except ValueError as e:
            return JsonResponse({'error': str(e)}, status=400)

        if amount <= 0:
            return JsonResponse({'error': 'amount must be greater than zero'}, status=400)

        # ---- 2. lock, check, write: all in one transaction ----
        with transaction.atomic():
            try:
                # select_for_update = row lock until this block ends
                invoice = Invoice.objects.select_for_update().get(id=pk)
            except Invoice.DoesNotExist:
                return JsonResponse({'error': 'Invoice not found'}, status=404)

            # can't collect money on a cancelled invoice
            if invoice.status == Invoice.Status.CANCELLED:
                return JsonResponse({'error': 'Invoice is cancelled'}, status=400)

            due = invoice.balance_due          # fresh, read under the lock
            if due <= 0:
                return JsonResponse({'error': 'Invoice is already fully paid'}, status=400)

            if amount > due:
                return JsonResponse(
                    {'error': f'Amount is more than the balance due (LKR {due:,.2f})'},
                    status=400,
                )

            Payment.objects.create(
                invoice=invoice,
                kind=kind,
                amount=amount,
                paid_at=data.get('paid_at') or timezone.now(),
                recorded_by=request.user,
            )

            # re-derive status from the live balance
            if invoice.balance_due <= 0:
                invoice.status = Invoice.Status.PAID
            else:
                invoice.status = Invoice.Status.PARTIALLY_PAID
            invoice.save()

        return JsonResponse(invoice_to_dict(invoice, full=True), status=201)

@method_decorator(csrf_exempt, name='dispatch')
class InvoiceMarkPaidView(View):

    # POST /api/invoices/<int:pk>/mark-paid/
    #
    # One click clears whatever balance is left: writes a BALANCE
    # payment for the remainder and flips status to PAID. That
    # payment's timestamp becomes the date on the red PAID stamp.
    # Body: none (or {paid_at})

    def post(self, request, pk):

        # body is optional here — allow a backdated paid_at if sent
        try:
            data = json.loads(request.body) if request.body else {}
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        with transaction.atomic():
            try:
                # lock the row: a second click (or the other user) waits here,
                # then sees status PAID and gets a clean 400
                invoice = Invoice.objects.select_for_update().get(id=pk)
            except Invoice.DoesNotExist:
                return JsonResponse({'error': 'Invoice not found'}, status=404)

            if invoice.status == Invoice.Status.CANCELLED:
                return JsonResponse({'error': 'Invoice is cancelled'}, status=400)

            if invoice.status == Invoice.Status.PAID:
                return JsonResponse({'error': 'Invoice is already paid'}, status=400)

            remaining = invoice.balance_due      # read UNDER the lock

            # only write a row if there's actually something left to clear
            if remaining > 0:
                Payment.objects.create(
                    invoice=invoice,
                    kind=Payment.Kind.BALANCE,
                    amount=remaining,
                    paid_at=data.get('paid_at') or timezone.now(),
                    recorded_by=request.user,
                )

            invoice.status = Invoice.Status.PAID
            invoice.save()

        return JsonResponse(invoice_to_dict(invoice, full=True))

@method_decorator(csrf_exempt, name='dispatch')
class InvoiceCancelView(View):

    # POST /api/invoices/<int:pk>/cancel/
    #
    # Sets status to CANCELLED, records cancelled_at, and returns the
    # units to stock (CANCEL_RESTOCK). The row stays in the database —
    # the invoice number is spent, never reused.
    # Body: none (or {reason})

    def post(self, request, pk):
        try:
            data = json.loads(request.body) if request.body else {}
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
        reason = data.get('reason', '')

        with transaction.atomic():
            try:
                invoice = Invoice.objects.select_for_update().get(id=pk)
            except Invoice.DoesNotExist:
                return JsonResponse({'error': 'Invoice not found'}, status=404)

            # guard FIRST, before we touch anything — so a second cancel
            # can't restock the same invoice twice
            if invoice.status == Invoice.Status.CANCELLED:
                return JsonResponse({'error': 'Invoice is already cancelled'}, status=400)

            invoice.status = Invoice.Status.CANCELLED
            invoice.cancelled_at = timezone.now()
            if reason:
                invoice.notes = (invoice.notes + f'\nCancelled: {reason}').strip()
            invoice.save()

            # put the stock back
            stock_services.restock_invoice(
                invoice_id=invoice.id, invoice_number=invoice.invoice_number,
                user=request.user,
            )

        return JsonResponse(invoice_to_dict(invoice, full=True))

@method_decorator(csrf_exempt, name='dispatch')
class CompanyConfigView(View):

    # GET  /api/company-config/   → the current config
    # POST /api/company-config/   → publish new details (dedups automatically)

    def get(self, request):
        cfg = CompanyConfig.current()
        if cfg is None:
            return JsonResponse({'error': 'Company config not set up'}, status=404)
        return JsonResponse({
            'id': cfg.id,
            'company_email': cfg.company_email,
            'company_phone': cfg.company_phone,
            'terms_and_conditions': cfg.terms_and_conditions,
            'bank_details': cfg.bank_details,
        })

    def post(self, request):
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        cfg = CompanyConfig.get_or_publish(
            company_email=data.get('company_email', ''),
            company_phone=data.get('company_phone', ''),
            terms_and_conditions=data.get('terms_and_conditions', []),
            bank_details=data.get('bank_details', {}),
        )
        return JsonResponse({'id': cfg.id, 'is_current': cfg.is_current}, status=200)