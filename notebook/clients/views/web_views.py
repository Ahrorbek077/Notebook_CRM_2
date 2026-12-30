# notebook/clients/views/web_views.py
# O'zgarishlar:
#   1. ClientUpdateView — latitude/longitude qabul qiladi
#   2. SaleReceiptView  — chek ma'lumotlarini JSON qaytaradi

from notebook.catalog.models import Product, Category
from notebook.company.models import Branch
from notebook.clients.models import Client, Region
from notebook.sales.models import Sale, SaleItem, SaleReturn, SaleReturnItem
from notebook.payments.models import PaymentRefund
from notebook.clients.forms import ClientForm, RegionForm
from django.views.generic import ListView, CreateView, View, DetailView
from django.http import JsonResponse, HttpResponse
from django.shortcuts import get_object_or_404
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.db.models import Q, Sum, Prefetch, F, ExpressionWrapper, DecimalField, OuterRef, Subquery, IntegerField
from django.contrib.auth.mixins import LoginRequiredMixin
from decimal import Decimal, InvalidOperation
from django.db.models.functions import Coalesce
from django.utils.decorators import method_decorator
from django.contrib.auth.decorators import login_required
from django.utils import timezone
import datetime
from notebook.business.mixins import BusinessRequiredMixin


class ClientListView(LoginRequiredMixin, BusinessRequiredMixin, ListView):
    model = Client
    template_name = "client.html"
    context_object_name = "clients"
    paginate_by = 100

    def get_queryset(self):
        from notebook.containers.models import ClientContainer
        # ── Har mijoz uchun umumiy idish sonini bitta Subquery bilan olamiz ──
        # (N+1 emas — barcha mijoz uchun bitta qo'shimcha SELECT)
        container_total_sq = ClientContainer.objects.filter(
            client=OuterRef('pk')
        ).values('client').annotate(
            total=Sum('quantity')
        ).values('total')

        qs = Client.objects.filter(business=self.request.business).select_related('region').annotate(
            container_total=Coalesce(
                Subquery(container_total_sq, output_field=IntegerField()), 0
            )
        ).order_by("-created_at")
        search    = self.request.GET.get("search", "").strip()
        region_id = self.request.GET.get("region", "").strip()
        balance   = self.request.GET.get("balance", "").strip()  # debt | advance | clear
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(phone__icontains=search))
        if region_id:
            qs = qs.filter(region_id=region_id)
        if balance == "debt":
            qs = qs.filter(total_debt__gt=0)
        elif balance == "advance":
            qs = qs.filter(advance_balance__gt=0)
        elif balance == "clear":
            qs = qs.filter(total_debt=0, advance_balance=0)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['form'] = ClientForm()
        context['regions'] = Region.objects.filter(is_active=True, business=self.request.business)
        context['selected_region'] = self.request.GET.get("region", "")
        context['selected_balance'] = self.request.GET.get("balance", "")
        context['grand_total_containers'] = self.get_queryset().aggregate(
            total=Coalesce(Sum('container_total'), 0)
        )['total']
        return context

    def get(self, request, *args, **kwargs):
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return self.get_ajax_response()
        return super().get(request, *args, **kwargs)

    def get_ajax_response(self):
        queryset = self.get_queryset()

        # ── Barcha filterlangan clientlarning UMUMIY summasi — bitta query ──
        # Pagination bo'yicha emas, butun queryset bo'yicha hisoblanadi
        grand_totals = queryset.aggregate(
            grand_debt=Coalesce(Sum('total_debt'), Decimal('0')),
            grand_advance=Coalesce(Sum('advance_balance'), Decimal('0')),
            grand_containers=Coalesce(Sum('container_total'), 0),
        )

        paginator = Paginator(queryset, self.paginate_by)
        page_number = self.request.GET.get('page', 1)
        try:
            page_obj = paginator.page(page_number)
        except (PageNotAnInteger, EmptyPage):
            page_obj = paginator.page(1)

        clients_data = [
            {
                "id": c.id,
                "name": c.name,
                "phone": c.phone,
                "address": c.address or "",
                "region_id": c.region_id or "",
                "region_name": c.region.name if c.region else "",
                "total_debt": float(c.total_debt),
                "advance_balance": float(c.advance_balance),
                # ── Map koordinatalari ──────────────────────────────────────
                "latitude":  float(c.latitude)  if c.latitude  else None,
                "longitude": float(c.longitude) if c.longitude else None,
                "has_location": c.has_location,
                "container_total": c.container_total,
                # ── SMS matni — bitta manbadan (Client.sms_text -> SmsService) ──
                # Shu bilan qo'lda va AJAX orqali chiqadigan SMS matni doim bir xil
                # (uz-Kiril) bo'ladi, JS ichida qayta yozilmaydi.
                "sms_text": c.sms_text,
            }
            for c in page_obj
        ]
        return JsonResponse({
            "clients": clients_data,
            "page": page_obj.number,
            "total_pages": paginator.num_pages,
            "has_next": page_obj.has_next(),
            "has_previous": page_obj.has_previous(),
            "total_count": paginator.count,
            # ── Barcha sahifalar bo'yicha UMUMIY yig'indi ──────────────────
            "grand_total_debt": float(grand_totals['grand_debt']),
            "grand_total_advance": float(grand_totals['grand_advance']),
            "grand_total_containers": int(grand_totals['grand_containers']),
            "selected_balance": self.request.GET.get("balance", ""),
        })


# ====================== CREATE ======================
class ClientCreateView(LoginRequiredMixin, BusinessRequiredMixin, CreateView):
    model = Client
    form_class = ClientForm

    def form_valid(self, form):
        form.instance.business = self.request.business
        form.save()
        return JsonResponse({"status": "created"})

    def form_invalid(self, form):
        return JsonResponse({
            "status": "error",
            "message": "Formada xatolik bor",
            "errors": form.errors
        }, status=400)


# ====================== UPDATE ======================
class ClientUpdateView(LoginRequiredMixin, BusinessRequiredMixin, View):
    def post(self, request):
        client_id = request.POST.get("client_id")
        try:
            client = Client.all_objects.get(id=client_id, business=request.business)
        except Client.DoesNotExist:
            return JsonResponse({"status": "error", "message": "Client topilmadi"}, status=404)

        client.name    = request.POST.get("name", client.name).strip()
        client.phone   = request.POST.get("phone", client.phone).strip()
        client.address = request.POST.get("address", client.address).strip()

        region_id = request.POST.get("region_id")
        if region_id:
            client.region_id = int(region_id)
        elif region_id == "":
            client.region = None

        # ── Koordinatalarni saqlash ─────────────────────────────────────────
        lat_str = request.POST.get("latitude", "").strip()
        lng_str = request.POST.get("longitude", "").strip()

        if lat_str and lng_str:
            try:
                client.latitude  = Decimal(lat_str)
                client.longitude = Decimal(lng_str)
            except InvalidOperation:
                return JsonResponse({"status": "error", "message": "Koordinata noto'g'ri"}, status=400)
        elif lat_str == "" and lng_str == "":
            # Ikkala maydon bo'sh — o'chirish
            client.latitude  = None
            client.longitude = None

        client.save()
        return JsonResponse({
            "status": "updated",
            "region_name": client.region.name if client.region else "",
            "has_location": client.has_location,
            "latitude":  float(client.latitude)  if client.latitude  else None,
            "longitude": float(client.longitude) if client.longitude else None,
        })


# ====================== DELETE ======================
class ClientDeleteView(LoginRequiredMixin, BusinessRequiredMixin, View):
    def post(self, request):
        client_id = request.POST.get("client_id")
        client = get_object_or_404(Client.all_objects, pk=client_id, business=request.business)
        if client.is_active:
            client.is_active = False
            client.save(update_fields=['is_active'])
            return JsonResponse({"status": "deleted", "message": "Mijoz soft delete qilindi"})
        else:
            return JsonResponse({"status": "error", "message": "Mijoz allaqachon o'chirilgan"}, status=400)


# ====================== DETAIL ======================
class ClientDetailView(LoginRequiredMixin, BusinessRequiredMixin, DetailView):
    model = Client
    template_name = "client_detail.html"
    context_object_name = "client"

    # Frontenddagi filter chiplari bilan mos: umumiy | day | week | month
    VALID_PERIODS = {'day', 'week', 'month'}

    def get_queryset(self):
        return Client.objects.filter(business=self.request.business).select_related('region')

    # ── Davr oralig'ini hisoblash — mijoz talabiga ko'ra: ────────────────────
    #   Kun   → bugungi kalendar kuni (00:00 dan hoziргача)
    #   Hafta → so'nggi 7 kun (aylanma oyna)
    #   Oy    → foydalanuvchi TANLAGAN aniq oy (1-sanadan oxirgi sanagacha)
    # Qaytaradi: (start, end) — end=None bo'lsa filtr yopiq chegarasiz (hozirgacha)
    def _period_range(self, period, month=None, year=None):
        if period not in self.VALID_PERIODS:
            return None, None  # umumiy — filtr yo'q

        now = timezone.localtime()

        if period == 'day':
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            return start, None

        if period == 'week':
            start = now - datetime.timedelta(days=7)
            return start, None

        if period == 'month':
            try:
                y = int(year) if year else now.year
                m = int(month) if month else now.month
                if not (1 <= m <= 12):
                    raise ValueError
            except (TypeError, ValueError):
                y, m = now.year, now.month

            tz = timezone.get_current_timezone()
            start = timezone.make_aware(datetime.datetime(y, m, 1, 0, 0, 0), tz)
            if m == 12:
                end = timezone.make_aware(datetime.datetime(y + 1, 1, 1, 0, 0, 0), tz)
            else:
                end = timezone.make_aware(datetime.datetime(y, m + 1, 1, 0, 0, 0), tz)
            return start, end

        return None, None

    # ── Jami sotilgan / jami to'langan — FAQAT 2 ta aggregate so'rov, N+1 yo'q ──
    # Diqqat: qarz (calculated_debt) va avans (client.advance_balance) — bu joriy
    # QOLDIQ balans, davriy emas — shuning uchun ular period bilan filtrlanmaydi,
    # doim umumiy holatini ko'rsatadi.
    def _compute_totals(self, client, period_start=None, period_end=None):
        sale_items = SaleItem.objects.filter(
            sale__client=client, sale__status=Sale.STATUS_ACTIVE
        )
        payments = client.payments.filter(is_cancelled=False)

        if period_start is not None:
            sale_items = sale_items.filter(sale__created_at__gte=period_start)
            payments   = payments.filter(created_at__gte=period_start)
        if period_end is not None:
            sale_items = sale_items.filter(sale__created_at__lt=period_end)
            payments   = payments.filter(created_at__lt=period_end)

        total_sold = sale_items.aggregate(
            total=Coalesce(
                Sum(ExpressionWrapper(
                    (F('quantity') - F('returned_quantity')) * F('price_at_sale'),
                    output_field=DecimalField()
                )),
                Decimal('0')
            )
        )['total']

        total_paid = payments.aggregate(
            total=Coalesce(
                Sum(F('amount') - F('refunded_amount'), output_field=DecimalField()),
                Decimal('0')
            )
        )['total']

        return total_sold, total_paid

    def get(self, request, *args, **kwargs):
        # ── Faqat davr filtri o'zgarganda — YENGIL AJAX javob ──
        # To'liq sahifa (tarix, mahsulotlar ro'yxati va h.k.) qayta yuklanmaydi,
        # faqat 2 ta aggregate so'rov bilan yangi summalar qaytariladi.
        #
        # DIQQAT: ba'zi Nginx/proxy sozlamalari "X-Requested-With" headerini olib
        # tashlaydi — shuning uchun faqat headerga tayanmaymiz, "ajax=1" query
        # parametri ham qo'shimcha (va asosiy) signal sifatida ishlatiladi.
        is_ajax = (
            request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or request.GET.get('ajax') == '1'
        )
        if is_ajax and 'period' in request.GET:
            self.object = self.get_object()
            period = request.GET.get('period', '').strip()
            month  = request.GET.get('month')
            year   = request.GET.get('year')
            period_start, period_end = self._period_range(period, month, year)
            total_sold, total_paid = self._compute_totals(self.object, period_start, period_end)
            return JsonResponse({
                'period': period if period in self.VALID_PERIODS else '',
                'total_sold': float(total_sold),
                'total_paid': float(total_paid),
                # ── Debug uchun — muammo davom etsa shu maydonlarga qarab tashxis qo'yamiz ──
                'debug': {
                    'period_start': period_start.isoformat() if period_start else None,
                    'period_end':   period_end.isoformat() if period_end else None,
                    'server_now':   timezone.localtime().isoformat(),
                },
            })
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        client = self.object

        sales = client.sales.filter(
            status=Sale.STATUS_ACTIVE
        ).prefetch_related(
            Prefetch('items', queryset=SaleItem.objects.select_related('product'))
        ).order_by('-created_at')[:30]

        sale_returns = SaleReturn.objects.filter(
            sale__client=client
        ).prefetch_related(
            Prefetch('items', queryset=SaleReturnItem.objects.select_related('sale_item__product'))
        ).select_related('sale').order_by('-created_at')[:30]

        payments_qs = client.payments.filter(is_cancelled=False)
        payments = list(payments_qs.order_by('-created_at')[:30])

        payment_refunds = PaymentRefund.objects.filter(
            payment__client=client
        ).select_related('payment').order_by('-created_at')[:30]

        # ── Balans kartochkalari — sahifa birinchi ochilganda joriy period bo'yicha ──
        selected_period = self.request.GET.get('period', '').strip()
        if selected_period not in self.VALID_PERIODS:
            selected_period = ''  # umumiy

        now = timezone.localtime()
        try:
            selected_month = int(self.request.GET.get('month') or now.month)
            if not (1 <= selected_month <= 12):
                selected_month = now.month
        except (TypeError, ValueError):
            selected_month = now.month
        try:
            selected_year = int(self.request.GET.get('year') or now.year)
        except (TypeError, ValueError):
            selected_year = now.year

        period_start, period_end = self._period_range(selected_period, selected_month, selected_year)
        total_sold, total_paid = self._compute_totals(client, period_start, period_end)

        history = []

        for sale in sales:
            items_list = sale.items.all()
            serialized_items = []
            for item in items_list:
                serialized_items.append({
                    'id': item.id,
                    'product': {'name': item.product.name},
                    'quantity': str(item.quantity),
                    'unit_label': item.product.get_unit_type_display(),
                    'returned_quantity': str(item.returned_quantity),
                    'remaining': str(item.get_remaining_quantity()),
                    'price_at_sale': float(item.price_at_sale),
                    'price_adjustment': float(item.price_adjustment),
                    'adjustment_abs': float(abs(item.price_adjustment)),
                    'subtotal': float(item.price_at_sale * item.quantity),
                    'returned_subtotal': float(item.price_at_sale * item.returned_quantity),
                })
            # Dona va kg ni qo'shib bo'lmaydi — mahsulot TURLARI sonini ko'rsatamiz
            product_types_count = len(serialized_items)
            history.append({
                'date': sale.created_at,
                'type': 'sale',
                'display_type': 'Sotuv',
                'badge': 'Qarz',
                'badge_color': 'bg-danger',
                'amount': float(sale.total_amount),
                'is_positive': False,
                'details': f"{product_types_count} xil mahsulot",
                'items': serialized_items,
                'serialized_items': serialized_items,
                'sale_id': sale.id,
            })

        for sale_return in sale_returns:
            returned_items = sale_return.items.all()
            total_returned = 0
            serialized_return_items = []
            for i in returned_items:
                subtotal = i.returned_quantity * i.sale_item.price_at_sale
                total_returned += subtotal
                serialized_return_items.append({
                    'product_name': i.sale_item.product.name,
                    'quantity': i.returned_quantity,
                    'price': float(i.sale_item.price_at_sale),
                    'subtotal': float(subtotal),
                })
            history.append({
                'date': sale_return.created_at,
                'type': 'sale_return',
                'display_type': 'Qaytarish',
                'badge': 'Qaytarildi',
                'badge_color': 'bg-warning text-dark',
                'amount': float(total_returned),
                'is_positive': True,
                'details': sale_return.reason or f"Sotuv #{sale_return.sale.id} dan",
                'items': serialized_return_items,
                'return_id': sale_return.id,
                'sale_id': sale_return.sale.id,
            })

        for payment in payments:
            history.append({
                'date': payment.created_at,
                'type': 'payment',
                'display_type': "To'lov",
                'badge': "To'langan",
                'badge_color': 'bg-success',
                'amount': float(payment.amount),
                'is_positive': True,
                'details': payment.note or 'Izohsiz',
                'payment_id': payment.id,
                'note': payment.note or '',
                'refunded_amount': float(payment.refunded_amount),
                'remaining_amount': float(payment.get_remaining_amount()),
                'is_fully_refunded': payment.is_fully_refunded(),
            })

        for refund in payment_refunds:
            history.append({
                'date': refund.created_at,
                'type': 'payment_refund',
                'display_type': "To'lov qaytarildi",
                'badge': 'Refund',
                'badge_color': 'bg-warning text-dark',
                'amount': float(refund.amount),
                'is_positive': False,
                'details': refund.reason or f"To'lov #{refund.payment.id} dan",
                'refund_id': refund.id,
                'payment_id': refund.payment.id,
                'reason': refund.reason or '',
            })

        history.sort(key=lambda x: x['date'], reverse=True)

        paginator = Paginator(history, 15)
        page_number = self.request.GET.get('history_page', 1)
        page_obj = paginator.get_page(page_number)

        context.update({
            'history': page_obj.object_list,
            'history_page_obj': page_obj,
            'sales': sales,
            'payments': payments,
            'total_sold': total_sold,
            'total_paid': total_paid,
            'calculated_debt': client.total_debt,
            'selected_period': selected_period,
            'selected_month': selected_month,
            'selected_year': selected_year,
            'year_choices': list(range(now.year, now.year - 4, -1)),  # joriy yil + oldingi 3 yil
            'products': Product.objects.filter(stock__gt=0, business=self.request.business).only('id', 'name', 'stock').order_by('name'),
            'categories': Category.objects.filter(is_active=True, business=self.request.business).only('id', 'name').order_by('name'),
            'branches': Branch.objects.filter(is_active=True, company__business=self.request.business).only('id', 'name').order_by('name'),
            # ── Map ─────────────────────────────────────────────────────────
            'google_maps_api_key': '',   # settings.GOOGLE_MAPS_API_KEY
        })
        return context


# ====================== RECEIPT VIEW ======================
# Sotuv chekini JSON formatda qaytaradi.
# Frontend (receipt.js) bu ma'lumotni oladi:
#   — Browser print (CSS @media print) uchun HTML modal
#   — Web Bluetooth API + ESC/POS uchun raw bytes
@method_decorator(login_required, name='dispatch')
class SaleReceiptView(BusinessRequiredMixin, View):
    def get(self, request, sale_id):
        sale = get_object_or_404(
            Sale.objects.select_related('client', 'user')
                        .prefetch_related('items__product'),
            id=sale_id, business=request.business
        )

        items = []
        for item in sale.items.all():
            p = item.product
            boxes, box_rem = None, 0
            if getattr(p, 'is_box_enabled', False) and getattr(p, 'units_per_box', None):
                boxes   = int(item.quantity // p.units_per_box)
                box_rem = item.quantity - boxes * p.units_per_box
            items.append({
                'name':       p.name,
                'qty':        str(item.quantity),
                'unit_label': p.get_unit_type_display(),
                'price':      float(item.price_at_sale),
                'subtotal':   float(item.price_at_sale * item.quantity),
                'boxes':      boxes,                      # karobkali bo'lmasa None
                'box_rem':    float(box_rem) if box_rem else 0,
            })

        receipt_data = {
            'sale_id':     sale.id,
            'business_name': sale.business.name if sale.business else 'Biznes',
            'client_name': sale.client.name,
            'client_phone': sale.client.phone,
            'cashier':     sale.user.get_full_name() if sale.user else '—',
            'date':        sale.created_at.strftime('%d.%m.%Y %H:%M'),
            'items':       items,
            'total':       float(sale.total_amount),
            'debt':        float(sale.client.total_debt),
            'advance':     float(sale.client.advance_balance),
        }
        return JsonResponse({'status': 'success', 'receipt': receipt_data})


class SaleReceiptPdfView(BusinessRequiredMixin, View):
    """Chekni SERVERDA PDF qilib beradi (Kirill/lotin/o'zbek harflari to'liq
    qo'llab-quvvatlanadi — DejaVu Sans shrifti orqali). Brauzer/telefon
    tomonidagi jsPDF'ning kirillni "ko'rmaslik" muammosini butunlay chetlab
    o'tadi."""

    def get(self, request, sale_id):
        from notebook.clients.services_receipt import build_receipt_pdf

        sale = get_object_or_404(
            Sale.objects.select_related('client', 'user')
                        .prefetch_related('items__product'),
            id=sale_id, business=request.business
        )
        pdf_bytes = build_receipt_pdf(sale)

        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="chek_{sale.id}.pdf"'
        return response


class SaleReceiptPngView(BusinessRequiredMixin, View):
    """Chekni SERVERDA PNG (rasm) qilib beradi.

    Ko'plab "label printer" mobil ilovalari (Eleph Label va h.k.) faqat
    rasm formatini ochib bera oladi, PDF'ni emas. "Ulashish" tugmasi shu
    endpoint orqali olingan PNG'ni yuboradi."""

    def get(self, request, sale_id):
        from notebook.clients.services_receipt import build_receipt_png

        sale = get_object_or_404(
            Sale.objects.select_related('client', 'user')
                        .prefetch_related('items__product'),
            id=sale_id, business=request.business
        )
        png_bytes = build_receipt_png(sale)

        response = HttpResponse(png_bytes, content_type='image/png')
        response['Content-Disposition'] = f'attachment; filename="chek_{sale.id}.png"'
        return response


class SaleReceiptEscposView(BusinessRequiredMixin, View):
    """Chekni ESC/POS RASTER BITMAP (rasm sifatida, matn emas) ko'rinishida
    qaytaradi — Bluetooth "Printer" tugmasi shu xom baytlarni to'g'ridan-
    to'g'ri printerga yuboradi. Bu kodlash/codepage muammosini butunlay
    chetlab o'tadi (qarang: build_receipt_escpos docstring)."""

    def get(self, request, sale_id):
        from notebook.clients.services_receipt import build_receipt_escpos

        sale = get_object_or_404(
            Sale.objects.select_related('client', 'user')
                        .prefetch_related('items__product'),
            id=sale_id, business=request.business
        )
        escpos_bytes = build_receipt_escpos(sale)

        response = HttpResponse(escpos_bytes, content_type='application/octet-stream')
        response['Content-Disposition'] = f'attachment; filename="chek_{sale.id}.bin"'
        return response


# ====================== QARZDORLAR RO'YXATI (printer uchun) ======================
# Faqat qarzi bor mijozlarni yengil JSON qilib qaytaradi (bazaga yozmaydi,
# keshlamaydi). Frontend (receipt.js -> printDebtors) uni Bluetooth printerga
# matn ko'rinishida yuboradi.
class DebtorsPrintView(LoginRequiredMixin, BusinessRequiredMixin, View):
    def get(self, request):
        qs = Client.objects.filter(business=request.business, total_debt__gt=0)

        region_name = ''
        region_id = request.GET.get('region', '').strip()
        if region_id.isdigit():
            qs = qs.filter(region_id=int(region_id))
            region_name = (Region.objects.filter(pk=int(region_id), business=request.business)
                           .values_list('name', flat=True).first() or '')

        rows = list(qs.order_by('-total_debt').values('name', 'phone', 'total_debt'))
        total = sum((r['total_debt'] for r in rows), Decimal('0'))

        return JsonResponse({
            'status': 'success',
            'business_name': request.business.name,
            'region': region_name,
            'date': timezone.localtime().strftime('%d.%m.%Y %H:%M'),
            'count': len(rows),
            'total': float(total),
            'clients': [
                {'name': r['name'], 'phone': r['phone'], 'debt': float(r['total_debt'])}
                for r in rows
            ],
        })


# ====================== REGION ======================
class RegionSaveView(LoginRequiredMixin, BusinessRequiredMixin, View):
    def post(self, request):
        region_id = request.POST.get("id")
        region = get_object_or_404(Region, pk=region_id, business=request.business) if region_id else None
        form = RegionForm(request.POST, instance=region)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.business = request.business
            obj.save()
            return JsonResponse({"status": "success", "id": obj.id, "name": obj.name, "order": obj.order})
        return JsonResponse({"status": "error", "errors": form.errors}, status=400)


class RegionDeleteView(LoginRequiredMixin, BusinessRequiredMixin, View):
    def post(self, request, pk):
        region = get_object_or_404(Region, pk=pk, business=request.business)
        if region.clients.exists():
            return JsonResponse({"status": "error", "message": "Bu region ishlatilgan!"}, status=400)
        region.is_active = False
        region.save(update_fields=["is_active"])
        return JsonResponse({"status": "success"})