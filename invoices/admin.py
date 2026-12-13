from django.contrib import admin

from .models import Invoice, InvoiceItem, Payment, InvoiceCounter, InvoiceEdit


class InvoiceItemInline(admin.TabularInline):
    model = InvoiceItem
    extra = 0
    readonly_fields = ("line_total",)


class PaymentInline(admin.TabularInline):
    model = Payment
    extra = 0
    readonly_fields = ("created_at",)

class InvoiceEditInline(admin.TabularInline):
    # The audit trail, read-only: edits are recorded, never authored by hand.
    model = InvoiceEdit
    extra = 0
    can_delete = False
    fields = (
        "edited_at", "edited_by", "total_before", "total_after",
        "amount_paid", "status_before", "status_after", "overridden",
    )
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = (
        "invoice_number", "customer", "status",
        "grand_total", "issue_date", "created_by",
    )
    list_filter = ("status", "warranty_stamp", "issue_date")
    search_fields = (
        "invoice_number", "customer__name", "customer__customer_code",
    )
    readonly_fields = (
        "invoice_number", "grand_total",
        "created_at", "updated_at", "cancelled_at",
    )
    inlines = [InvoiceItemInline, PaymentInline, InvoiceEditInline]
    date_hierarchy = "issue_date"


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("invoice", "kind", "amount", "paid_at", "recorded_by")
    list_filter = ("kind", "paid_at")
    search_fields = ("invoice__invoice_number",)


@admin.register(InvoiceCounter)
class InvoiceCounterAdmin(admin.ModelAdmin):
    list_display = ("year", "last_no")
    readonly_fields = ("year", "last_no")


@admin.register(InvoiceEdit)
class InvoiceEditAdmin(admin.ModelAdmin):
    # Every post-issue change to an invoice, newest first. Fully read-only:
    # the whole point of the trail is that it cannot be rewritten.
    list_display = (
        "invoice", "edited_at", "edited_by",
        "total_before", "total_after", "status_after", "overridden",
    )
    list_filter = ("overridden", "status_after", "edited_at")
    search_fields = ("invoice__invoice_number",)
    date_hierarchy = "edited_at"

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False