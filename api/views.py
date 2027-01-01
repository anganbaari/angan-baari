import csv
import io
import secrets
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import generics, permissions, status
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from shop.emails import send_order_cancelled_email, send_order_received_email, send_resend_email
from shop.password_reset import make_password_reset_token
from shop.models import (
    Category, CostEntry, CreditTransaction, Customer, InventoryMovement, Offer, POSSale, Product,
    ProductOrder, UserProfile, Wishlist, get_live_coupons,
)
from shop.views import (
    build_sale_receipt_data,
    create_inventory_movements_from_snapshot,
    create_order_inventory_movements,
    create_pos_sale,
    ensure_order_cancellation_stock_returned,
    format_weight,
    get_pos_operator,
    quote_cart_line,
    resolve_automatic_offer,
    resolve_combo_reference_price,
    resolve_pos_coupon,
    POSSaleValidationError,
    _is_owner_or_manager,
)

from shop import batch_report
from shop import bs_calendar
from shop import pl_report
from shop import reports as reports_lib

from .permissions import IsOwnerOrManager, IsStaffUser
from .serializers import (
    CartQuoteInputSerializer,
    CategorySerializer,
    ChangePasswordSerializer,
    CostEntryReadSerializer,
    CouponSerializer,
    CouponValidateSerializer,
    CreditRepaySerializer,
    CustomerCreateSerializer,
    CustomerSerializer,
    InventoryMovementReadSerializer,
    LoginSerializer,
    MAX_LINE_QTY,
    OrderCreateSerializer,
    OrderDetailSerializer,
    OrderHistorySerializer,
    OrderStatusSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PosQueueDismissedReportSerializer,
    PosQueueFailureAlertSerializer,
    PosRefundCreateSerializer,
    PosRestockSerializer,
    PosUnlockSerializer,
    POSSaleCreateSerializer,
    POSSaleReadSerializer,
    ProductOriginUpdateSerializer,
    ProductSerializer,
    ProductVariantSerializer,
    ProfileUpdateSerializer,
    SignupSerializer,
    WishlistItemSerializer,
    WishlistMoveToCartSerializer,
    WishlistSetVariantSerializer,
    WishlistToggleSerializer,
)


# ─── PUBLIC READ ────────────────────────────────────────────────

class ProductListView(generics.ListAPIView):
    serializer_class = ProductSerializer
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get_queryset(self):
        qs = Product.objects.public().select_related('category').prefetch_related('variants').order_by('name')
        category_id = self.request.query_params.get('category')
        if category_id:
            qs = qs.filter(category_id=category_id)
        return qs


class ProductDetailView(generics.RetrieveAPIView):
    queryset = Product.objects.public().select_related('category').prefetch_related('variants')
    serializer_class = ProductSerializer
    authentication_classes = []
    permission_classes = [permissions.AllowAny]


class ProductDetailBySlugView(generics.RetrieveAPIView):
    """Slug-based lookup, for frontends (e.g. the Next.js shop) that only
    know the slug, matching how the Django site's own product_detail view
    looks products up. Additive alongside ProductDetailView (by id) —
    neither replaces the other."""

    queryset = Product.objects.public().select_related('category').prefetch_related('variants')
    serializer_class = ProductSerializer
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    lookup_field = 'slug'
    lookup_url_kwarg = 'slug'


class CategoryListView(generics.ListAPIView):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer
    authentication_classes = []
    permission_classes = [permissions.AllowAny]


# ─── STAFF-ONLY READ ────────────────────────────────────────────

class InventoryMovementListView(generics.ListAPIView):
    """Separate v1 GET-capable view onto the ledger. The original
    /api/inventory/movements/ (shop/api_urls.py) only supports POST, is
    token-authed for ABMS, and is untouched by this app."""

    serializer_class = InventoryMovementReadSerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def get_queryset(self):
        qs = InventoryMovement.objects.select_related('product', 'variant').order_by('-created_at')
        product_id = self.request.query_params.get('product')
        movement_type = self.request.query_params.get('movement_type')
        source = self.request.query_params.get('source')
        if product_id:
            qs = qs.filter(product_id=product_id)
        if movement_type:
            qs = qs.filter(movement_type=movement_type)
        if source:
            qs = qs.filter(source=source)
        return qs


class CostEntryListView(generics.ListAPIView):
    """GET /api/v1/costs/ — staff-only, session-authed read view onto the
    cost ledger synced from ABMS (shop.costs_views.CostSyncView,
    /api/costs/sync/, token-authed, is the write path and untouched here).
    Same permission style as InventoryMovementListView above. For the
    future P&L dashboard."""

    serializer_class = CostEntryReadSerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def get_queryset(self):
        qs = CostEntry.objects.all().order_by('-date', '-received_at')
        date_from = parse_date(self.request.query_params.get('from', ''))
        date_to = parse_date(self.request.query_params.get('to', ''))
        cost_centre = self.request.query_params.get('cost_centre')
        if date_from:
            qs = qs.filter(date__gte=date_from)
        if date_to:
            qs = qs.filter(date__lte=date_to)
        if cost_centre:
            qs = qs.filter(cost_centre=cost_centre)
        return qs


# ─── POS SALES (staff-only list + create) ──────────────────────

def _wholesale_authorized_for_request(request):
    """Wholesale/price-override authorization, decided by the CURRENTLY
    PIN-unlocked operator on THIS session -- the operator decides, not
    whichever Django session happens to be logged into the terminal (see
    POSSaleView.post()'s own comment for why request.user was wrong here).

    Deliberately ignores queued_operator_id. That field (POSSaleCreateSerializer)
    is a plain, client-supplied integer with no server-side proof it
    corresponds to a real PIN unlock on this session -- get_pos_operator()'s
    own docstring is explicit that it exists only to fix sale ATTRIBUTION
    for a replayed offline sale, on the reasoning that attribution "grants
    no additional access" since every POST here already requires a live
    is_staff session regardless. That reasoning holds for attribution; it
    does NOT hold for authorization -- if this function trusted
    queued_operator_id, any staff session (a cashier's own included) could
    POST a queued-looking sale with queued_operator_id set to an owner's
    user id and buy itself wholesale pricing. So this resolves the operator
    fresh from request.session only (get_pos_operator(request), no
    queued_operator_id argument), same as a live (non-replayed) sale would.

    Fails closed (False) if nobody is currently unlocked on this session --
    same as any other missing-operator case elsewhere in this module.

    A queued wholesale sale whose operator has since changed (a cashier PIN-
    unlocked after the owner who queued it, or the terminal is simply
    locked when the queue flushes) is REJECTED on replay with the same
    403/reason='wholesale_unauthorized' a live attempt would get -- which
    the offline queue (static/js/pos-offline-queue.js) already buckets as
    'needsReauth' for any 401/403, the same non-destructive state a locked
    terminal produces: the entry stays in the queue, nothing is lost, no
    false failure alert fires. It replays successfully once the original
    (or another owner/manager) operator is live-unlocked on this session
    again."""
    if not request.session.get('pos_operator_id'):
        return False
    try:
        live_operator = get_pos_operator(request)
    except POSSaleValidationError:
        return False
    return _is_owner_or_manager(live_operator)


class POSSaleView(generics.ListAPIView):
    """GET: sale history (staff-only). POST: create a sale via the API —
    delegates to create_pos_sale() (shop/views.py). This is the only way a
    POS sale gets created: templates/pos.html's completeSaleBtn posts here
    directly (POS-PWA Phase 1) — the earlier plain-Django-view wrapper
    (pos_create_sale, at /pos/sale/) was removed once nothing called it
    anymore."""

    queryset = POSSale.objects.select_related('cashier').order_by('-created_at')
    serializer_class = POSSaleReadSerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def post(self, request, *args, **kwargs):
        input_serializer = POSSaleCreateSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        data = input_serializer.validated_data

        customer = None
        customer_id = data.get('customer_id')
        if customer_id:
            try:
                customer = Customer.objects.get(id=customer_id)
            except Customer.DoesNotExist:
                return Response({'status': 'error', 'message': 'Customer not found.'}, status=400)

        try:
            operator_user = get_pos_operator(request, queued_operator_id=data.get('queued_operator_id'))
            sale, created = create_pos_sale(
                client_sale_id=data['client_sale_id'],
                cart=data['cart'],
                payments=data['payments'],
                operator_user=operator_user,
                customer=customer,
                note_prefix='POS sale (API)',
                coupon_code=data.get('coupon_code'),
                is_wholesale=data.get('is_wholesale', False),
                # The CURRENTLY PIN-unlocked operator decides, not whichever
                # Django session happens to be logged into the terminal --
                # the terminal login can stay active all day while
                # different staff take turns via PIN (same reasoning as
                # operator_user above), so a flag computed from
                # request.user alone would let a cashier inherit an
                # owner's wholesale authorization just by PIN-unlocking on
                # their session. See _wholesale_authorized_for_request()'s
                # own docstring for why this deliberately does NOT reuse
                # operator_user (queued_operator_id, used for attribution
                # above, is not trustworthy for authorization).
                # create_pos_sale() itself still enforces this (fails
                # closed if omitted) — this is just where it's computed.
                wholesale_authorized=_wholesale_authorized_for_request(request),
                cash_tendered=data.get('cash_tendered'),
            )
        except POSSaleValidationError as e:
            # `reason` lets the offline queue (static/js/pos-offline-queue.js)
            # tell "a coupon/offer this sale relied on is no longer valid"
            # apart from every other 400 -- only ever set for that specific
            # class of failure (see POSSaleValidationError's docstring), so
            # this key is simply absent for every other validation error,
            # same response shape as before.
            body = {'status': 'error', 'message': e.message}
            if e.reason:
                body['reason'] = e.reason
            return Response(body, status=e.status)

        # build_sale_receipt_data() (shop/views.py) is the SAME helper
        # pos_receipt_view() uses for the printable receipt -- called here
        # on `sale` itself (never on anything computed only at create
        # time), so a replay of the same client_sale_id (created=False,
        # nothing new written) returns byte-identical lines/payments/VAT
        # figures to the original call, and a later reprint always
        # matches what this response already showed.
        #
        # The sale is already fully committed by this point -- whatever
        # create_pos_sale() did (InventoryMovement rows, POSSalePayment
        # rows, etc.) happened inside its OWN transaction.atomic(), which
        # has already returned successfully. A problem building this
        # extra receipt-shaped data must never turn an already-saved sale
        # into what pos.html's completeSaleBtn handler would read as a
        # failure (risking a confusing re-ring-up of a sale that actually
        # went through) -- so this is best-effort: on any failure here,
        # the response still carries every key it always has, just none
        # of the new ones.
        try:
            receipt_data = build_sale_receipt_data(sale)
        except Exception:
            receipt_data = {}

        return Response(
            {
                'status': 'ok', 'sale_number': sale.sale_number, 'total': str(sale.total_amount),
                'discount_amount': str(sale.discount_amount), 'round_off_amount': str(sale.round_off_amount),
                **receipt_data,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PosQueueFailureAlertView(APIView):
    """POST /api/v1/pos/queue/report-failed/ — staff-only. The offline sale
    queue (static/js/pos-offline-queue.js) calls this exactly once, the
    moment a queued sale's replay comes back with a real validation/stock
    rejection rather than a network or auth failure (posReplayQueue()'s
    'failed' branch, not 'pending'/'needsReauth') — an entry in that state
    is never retried automatically again.

    A failed queue entry otherwise only ever exists in that one device's
    IndexedDB: if the browser data is cleared, the device is wiped, or the
    PWA is reinstalled, there would be zero server-side trace a sale was
    ever attempted — and the cashier already told that customer the sale
    went through (the whole point of queuing is not blocking them at the
    till). This can't recover the sale itself (the server already rejected
    it for a real reason, re-trying won't change that), it just makes sure
    a human actually sees it happened — same low-effort Telegram-alert
    pattern already used for low-stock crossings (shop/signals.py)."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def post(self, request, *args, **kwargs):
        from shop.emails import send_telegram

        serializer = PosQueueFailureAlertSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        cart = data['payload'].get('cart') or []
        sale_payments = data['payload'].get('payments') or []
        try:
            total = sum(float(p.get('amount') or 0) for p in sale_payments)
        except (TypeError, ValueError):
            total = 0

        send_telegram(
            '⚠️ <b>Queued POS sale failed to sync</b>\n'
            f'Staff: {request.user.get_full_name() or request.user.username}\n'
            f"client_sale_id: {data['client_sale_id']}\n"
            f'Amount: Rs. {total:.2f}, {len(cart)} line(s)\n'
            f"Reason: {data.get('error') or 'unknown'}\n"
            'This sale is NOT recorded — check with the cashier.'
        )
        return Response({'status': 'ok'})


class PosQueueDismissedReportView(APIView):
    """POST /api/v1/pos/queue/report-dismissed/ — staff-only. Called once,
    right before static/js/pos-offline-queue.js's posQueueRemove()
    permanently deletes a stockConflict/offerChanged/failed queue entry
    that staff have confirmed (openQueuePanel()'s Dismiss confirmation step
    in pos.html) they're giving up on.

    Unlike PosQueueFailureAlertView above — fired automatically, once, the
    moment an entry FIRST turns 'failed', deliberately best-effort — this
    one is NOT allowed to fail silently: a queue entry is a device-local
    IndexedDB record with zero server-side trace of its own, so if this
    report never reaches the owner, Dismiss has just destroyed the only
    remaining evidence that sale was ever attempted. pos.html only removes
    the entry from the queue AFTER this call returns 200; a non-2xx
    response (including send_telegram actually failing to reach Telegram,
    not just this request failing to reach the server) means the entry
    stays in the queue with an explicit "can't dismiss offline" message.

    Resolves as much as it can from the raw queued payload into a human-
    readable summary (product/variant/unit names, the customer, the
    operator) for whoever reads the Telegram message to re-enter the sale
    or reconcile it by hand — anything that no longer resolves (a deleted
    product, variant, customer, or staff profile) is reported as such
    rather than silently dropped, since this message is the only remaining
    safety net for this sale."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def post(self, request, *args, **kwargs):
        from decimal import Decimal, InvalidOperation

        from shop.emails import send_telegram
        from shop.models import Customer, Product, ProductSellingUnit, ProductVariant, UserProfile

        serializer = PosQueueDismissedReportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        payload = data['payload']
        cart = payload.get('cart') or []
        sale_payments = payload.get('payments') or []

        lines = []
        for line in cart:
            try:
                name = Product.objects.get(id=line.get('product_id')).name
            except (Product.DoesNotExist, ValueError, TypeError):
                name = f"[deleted product #{line.get('product_id')}]"
            detail_bits = []
            if line.get('variant_id'):
                try:
                    variant = ProductVariant.objects.get(id=line['variant_id'])
                    detail_bits.append(f'{variant.weight}kg animal')
                except (ProductVariant.DoesNotExist, ValueError, TypeError):
                    detail_bits.append(f"variant #{line['variant_id']} (no longer found)")
            elif line.get('weight'):
                detail_bits.append(f"{line['weight']}kg")
            elif line.get('unit_id'):
                try:
                    unit = ProductSellingUnit.objects.get(id=line['unit_id'])
                    detail_bits.append(f"{line.get('qty', 1)} {unit.get_name_display()}")
                except (ProductSellingUnit.DoesNotExist, ValueError, TypeError):
                    detail_bits.append(f"qty {line.get('qty', 1)}, unit #{line['unit_id']} (no longer found)")
            elif line.get('qty'):
                detail_bits.append(f"qty {line['qty']}")
            lines.append(f"  • {name} ({', '.join(detail_bits) or '1'})")

        try:
            total = sum(Decimal(str(p.get('amount') or 0)) for p in sale_payments)
        except (TypeError, ValueError, InvalidOperation):
            total = Decimal('0')
        payment_bits = ', '.join(
            f"{p.get('method')}: Rs.{p.get('amount')}" for p in sale_payments
        ) or 'none recorded'

        customer_label = 'none (cash/non-credit sale)'
        customer_id = payload.get('customer_id')
        if customer_id:
            try:
                customer_label = Customer.objects.get(id=customer_id).name
            except (Customer.DoesNotExist, ValueError, TypeError):
                customer_label = f'[deleted customer #{customer_id}]'

        operator_label = 'unknown (not recorded)'
        operator_id = payload.get('queued_operator_id')
        if operator_id:
            try:
                operator_user = UserProfile.objects.select_related('user').get(user_id=operator_id).user
                operator_label = operator_user.get_full_name() or operator_user.username
            except (UserProfile.DoesNotExist, ValueError, TypeError):
                operator_label = f'[staff id {operator_id}, no longer found]'

        message = (
            '🗑 <b>Queued POS sale dismissed — needs manual reconciliation</b>\n'
            f"client_sale_id: {data['client_sale_id']}\n"
            f"Originally rung up: {data.get('queued_at') or 'unknown'}\n"
            f'Operator: {operator_label}\n'
            f'Customer: {customer_label}\n'
            'Items:\n' + '\n'.join(lines) + '\n'
            f'Payments: {payment_bits}\n'
            f'Total: Rs. {total:.2f}\n'
            f"Stuck as: {data['status']} — {data.get('last_error') or 'no error message recorded'}\n"
            'This sale was NEVER recorded in the system. If the customer paid, '
            'reconcile by hand; if it should still go through, re-enter it as a new sale.'
        )
        try:
            send_telegram(message, raise_on_failure=True)
        except Exception:
            return Response(
                {'status': 'error', 'message': 'Could not send the report — try again once online.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({'status': 'ok'})


class CouponValidateView(APIView):
    """POST /api/v1/pos/coupon/validate/ — live coupon preview for the POS
    screen: checks a code against the current cart subtotal and returns the
    discount without creating or changing anything (no used_count
    increment, no sale). The actual sale still re-validates the same
    coupon from scratch in create_pos_sale() via resolve_pos_coupon(),
    which is the only place a coupon is ever actually consumed — this view
    exists purely so staff see the discount before tapping Complete Sale.

    `subtotal` is trusted as-is here (this is a preview only, never
    authoritative) but pos.html is responsible for sending only the
    coupon-eligible portion of the cart -- excluding any offer/combo-
    discounted lines -- via its own couponEligibleSubtotal(), the same
    restricted-subtotal rule create_pos_sale() enforces for real. This view
    has no visibility into individual cart lines to enforce that itself."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def post(self, request, *args, **kwargs):
        serializer = CouponValidateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        coupon_obj, discount_amount, error = resolve_pos_coupon(data['code'], data['subtotal'])
        if error:
            return Response({'status': 'error', 'message': error}, status=400)
        if not coupon_obj:
            return Response({'status': 'error', 'message': 'Enter a coupon code.'}, status=400)

        return Response({
            'status': 'ok',
            'code': coupon_obj.code,
            'discount_amount': str(discount_amount),
        })


class PosOffersListView(APIView):
    """GET /api/v1/pos/offers/ — POS Phase D: live Offers (percent/fixed
    product discounts and combo bundles) for the offers picker, fetched
    on demand rather than baked into the initial /pos/ page payload, since
    a terminal can stay unlocked all day (see PosUnlockView) while an
    offer's is_live() window starts or ends mid-shift.

    A product/bundle item still being listed here doesn't guarantee it'll
    still be available by the time the cashier taps Complete Sale —
    resolve_pos_offer_discount()/resolve_pos_combo_lines() in
    shop/views.py are the actual source of truth, re-checked fresh at sale
    time, exactly like the coupon preview above. This is read-only and
    makes no changes."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def get(self, request, *args, **kwargs):
        from shop.models import Offer

        now = timezone.now()
        live_offers = Offer.objects.filter(is_active=True, start_date__lte=now, end_date__gte=now)

        discount_offers = []
        combo_offers = []

        for offer in live_offers:
            if offer.discount_type == 'combo':
                bundle_items = list(offer.bundle_items.select_related('product').all())
                if not bundle_items:
                    continue
                natural_total = offer.get_bundle_natural_total()
                if natural_total <= 0:
                    continue

                items = []
                for bi in bundle_items:
                    item = {
                        'bundle_item_id': bi.id,
                        'product_id': bi.product_id,
                        'product_name': bi.product.name,
                        'pricing_mode': bi.product.pricing_mode,
                        'quantity': str(bi.quantity),
                        'unit_label': 'kg' if bi.product.pricing_mode == 'fixed_weight' else (
                            bi.product.weight_unit_label if bi.product.pricing_mode == 'variable_weight' else ''
                        ),
                        'available': bi.product.is_available,
                    }
                    if bi.product.pricing_mode == 'fixed_weight':
                        available_variants = list(bi.product.available_variants())
                        reference_price = resolve_combo_reference_price(bi, available_variants)
                        item['available_variants'] = [
                            {
                                'id': v.id, 'weight': str(v.weight), 'label': v.label,
                                'total_price': str(v.total_price()),
                                # So the variant picker can show "(included)" vs
                                # "(+Rs. X)" before the cashier commits to one --
                                # resolve_pos_combo_lines() recomputes this same
                                # upcharge authoritatively at sale time regardless.
                                'upcharge': str(max(Decimal('0'), v.total_price() - reference_price))
                                if reference_price is not None else '0',
                            }
                            for v in available_variants
                        ]
                        item['available'] = bi.product.is_available and bool(item['available_variants'])
                    items.append(item)

                combo_offers.append({
                    'offer_id': offer.id,
                    'title': offer.title,
                    'combo_price': str(offer.combo_price or natural_total),
                    'natural_total': str(natural_total),
                    'items': items,
                    'fully_available': all(i['available'] for i in items),
                })
            else:
                for product in offer.get_products():
                    if not product.price or product.price <= 0:
                        continue
                    discount_offers.append({
                        'offer_id': offer.id,
                        'title': offer.title,
                        'product_id': product.id,
                        'product_name': product.name,
                        'pricing_mode': product.pricing_mode,
                        'original_price': str(product.price),
                        'discounted_price': str(offer.discounted_price(product.price)),
                        'discount_type': offer.discount_type,
                        'discount_value': str(offer.discount_value),
                        'available': product.is_available,
                    })

        return Response({'discount_offers': discount_offers, 'combo_offers': combo_offers})


class PosStockListView(APIView):
    """GET /api/v1/pos/stock/ — the POS stock screen's data: every non-
    fixed_weight product's current stock, low-stock threshold/flag, restock
    method, and last-restocked date, including disabled (is_available=False)
    products — unlike pos_view()'s embedded PRODUCTS blob, which is filtered
    to is_available=True only (see shop/views.py's pos_view()), this screen
    needs disabled products too so staff can see (and restock) something
    that's run all the way out.

    Reuses get_stock_table_rows() in shop/stock.py — the exact same function
    ProductAdmin's stock column uses — so the two can never show different
    numbers for the same product. Read-only, makes no changes."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def get(self, request, *args, **kwargs):
        from shop.stock import get_stock_table_rows

        return Response([
            {
                'product_id': row['product_id'],
                'name': row['name'],
                'current_stock': str(row['current_stock']),
                'low_stock_threshold': row['low_stock_threshold'],
                'is_low': row['is_low'],
                'origin': row['origin'],
                'restock_method': row['restock_method'],
                'last_restocked_at': row['last_restocked_at'].isoformat() if row['last_restocked_at'] else None,
                'is_available': row['is_available'],
            }
            for row in get_stock_table_rows()
        ])


class PosRestockView(APIView):
    """POST /api/v1/pos/restock/ — a direct operator-entered restock from
    the POS stock screen. Picks movement_type='harvest' if this restock's
    explicit origin is 'farm', 'purchase' otherwise (a separate concept
    from both 'harvest' and 'adjustment_add' — see InventoryMovement.
    MOVEMENT_TYPE_CHOICES). source='pos'. full_clean() is called explicitly
    inside transaction.atomic() — DRF's serializer validation does NOT call
    Model.clean() on its own, and this is a direct operator-entered
    movement (not a best-effort website write), so it gets the same strict
    treatment create_pos_sale()/create_inventory_movements_from_snapshot()
    already use for POS-originated movements.

    origin is a per-restock field on the request (PosRestockSerializer),
    deliberately NOT derived from product.origin: a normally farm-grown
    product is occasionally bought in when the farm has none that day, and
    the ledger needs to record what actually happened, not the product's
    usual default. The POS restock modal pre-selects product.origin so the
    common case is still one click. Changing the product's own default
    going forward is a separate action — see PosProductOriginUpdateView.

    Fixed-weight products (goats/chickens) are rejected here — they're
    restocked by adding a new ProductVariant row (a new animal), not by a
    plain quantity movement, same exclusion as the stock table itself."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def post(self, request, *args, **kwargs):
        from shop.models import Product

        serializer = PosRestockSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            product = Product.objects.get(id=data['product_id'])
        except Product.DoesNotExist:
            return Response({'status': 'error', 'message': 'Product not found.'}, status=404)

        if product.pricing_mode == 'fixed_weight':
            return Response(
                {'status': 'error', 'message': 'Fixed-weight products are restocked by adding a new animal, not here.'},
                status=400,
            )

        movement_type = 'harvest' if data['origin'] == 'farm' else 'purchase'

        try:
            with transaction.atomic():
                movement = InventoryMovement(
                    product=product, movement_type=movement_type, source='pos',
                    quantity=data['quantity'], note=data.get('note') or '',
                )
                movement.full_clean()
                movement.save()
        except DjangoValidationError as e:
            message = '; '.join(e.messages) if hasattr(e, 'messages') else str(e)
            return Response({'status': 'error', 'message': message}, status=400)

        # A restock crossing stock from <=0 back to positive may have just
        # flipped product.is_available via the existing sync_availability_
        # from_stock signal (shop/signals.py) -- refresh so the response
        # reflects that instead of the pre-save value still held in memory.
        product.refresh_from_db()
        current_stock = InventoryMovement.current_stock(product)
        return Response({
            'status': 'ok',
            'product_id': product.id,
            'current_stock': str(current_stock),
            'is_low': current_stock < product.low_stock_threshold,
            'is_available': product.is_available,
            'last_restocked_at': movement.created_at.isoformat(),
            'movement_type': movement_type,
        }, status=status.HTTP_201_CREATED)


class PosProductOriginUpdateView(APIView):
    """PATCH /api/v1/pos/products/<product_id>/origin/ — changes a
    product's own default origin going forward (the inline edit control
    next to "Restock Method" on the POS stock screen), separate from
    PosRestockView's per-restock origin override above: this is for when a
    product's actual long-term sourcing changes (you start growing
    something you used to buy, or vice versa), not for recording what
    happened on one specific restock."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def patch(self, request, *args, **kwargs):
        from shop.models import Product

        serializer = ProductOriginUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            product = Product.objects.get(id=kwargs['product_id'])
        except Product.DoesNotExist:
            return Response({'status': 'error', 'message': 'Product not found.'}, status=404)

        product.origin = serializer.validated_data['origin']
        product.save(update_fields=['origin'])
        return Response({
            'status': 'ok',
            'product_id': product.id,
            'origin': product.origin,
            'restock_method': 'Own farm' if product.origin == 'farm' else 'Outsourced',
        })


class PosUnlockView(APIView):
    """POST /api/v1/pos/unlock/ — POS Phase A: identifies which staff member
    is actually standing at a shared POS terminal right now, layered on top
    of (not instead of) the terminal's own is_staff session login, which
    stays active all day regardless of who's currently operating it.

    Lockout state lives in request.session — per terminal/browser session,
    not per user — matching that same "one login, many operators" model:
    the failed-attempt counter tracks bad guesses at THIS register, not
    against any particular staff account.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    MAX_ATTEMPTS = 7
    LOCKOUT_SECONDS = 5 * 60

    def post(self, request, *args, **kwargs):
        serializer = PosUnlockSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        pin = serializer.validated_data['pin']

        lockout_until_raw = request.session.get('pos_lockout_until')
        if lockout_until_raw:
            lockout_until = parse_datetime(lockout_until_raw)
            now = timezone.now()
            if lockout_until and lockout_until > now:
                return Response(
                    {'error': 'locked_out', 'retry_after_seconds': int((lockout_until - now).total_seconds())},
                    status=status.HTTP_403_FORBIDDEN,
                )
            # Lockout has expired -- clear it so a fresh set of attempts can start.
            del request.session['pos_lockout_until']

        matched_profile = None
        for profile in UserProfile.objects.exclude(pin_hash='').filter(
            user__is_staff=True, user__is_active=True,
        ).select_related('user'):
            if profile.check_pin(pin):
                matched_profile = profile
                break

        if matched_profile:
            request.session['pos_failed_attempts'] = 0
            user = matched_profile.user
            # This is the one place operator identity gets established --
            # sale creation and credit repayment both read it back from the
            # session rather than trusting a client-supplied operator_id,
            # so a request can't just claim to be any staff member without
            # that person actually having entered their PIN on this
            # terminal/session.
            request.session['pos_operator_id'] = user.id
            request.session['pos_operator_unlocked_at'] = timezone.now().isoformat()
            return Response({
                'id': user.id,
                'name': user.get_full_name() or user.username,
                'role': matched_profile.role,
            })

        attempts = request.session.get('pos_failed_attempts', 0) + 1
        if attempts >= self.MAX_ATTEMPTS:
            request.session['pos_lockout_until'] = (
                timezone.now() + timedelta(seconds=self.LOCKOUT_SECONDS)
            ).isoformat()
            request.session['pos_failed_attempts'] = 0
            return Response({'error': 'invalid_pin'}, status=status.HTTP_401_UNAUTHORIZED)

        request.session['pos_failed_attempts'] = attempts
        return Response(
            {'error': 'invalid_pin', 'attempts_remaining': self.MAX_ATTEMPTS - attempts},
            status=status.HTTP_401_UNAUTHORIZED,
        )


class PosLockView(APIView):
    """POST /api/v1/pos/lock/ — clears the session's operator identity.
    What the frontend's idle timer calls to show the lock overlay; after
    this, sale creation and credit repayment on this session are rejected
    until someone unlocks again via a correct PIN. Doesn't touch the
    failed-attempt/lockout counters -- those are a separate concern from
    "who's currently identified as operating this terminal"."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def post(self, request, *args, **kwargs):
        request.session.pop('pos_operator_id', None)
        request.session.pop('pos_operator_unlocked_at', None)
        return Response({'status': 'ok'})


class PosOperatorStatusView(APIView):
    """GET /api/v1/pos/operator-status/ — lets a page confirm whether this
    session is still PIN-unlocked, without going through unlock/'s own PIN
    check. Added for the "PIN re-asked on every /pos/ <-> /pos/refund/
    navigation" fix: templates/pos.html used to force setLocked(true)
    unconditionally on every load, ignoring that the session's
    pos_operator_id (set by PosUnlockView) already survives navigation on
    its own. pos.html and templates/pos_refund.html now call this instead
    of assuming either "always locked" or "always still unlocked".

    Enforces its own idle window (IDLE_SECONDS, mirroring pos.html's
    client-side IDLE_LIMIT_MS) against pos_operator_unlocked_at -- a
    timestamp PosUnlockView already wrote but that nothing previously read
    back. A fresh, valid check refreshes that timestamp (the check itself
    is "the terminal is in active use" evidence), which is what lets
    activity on /pos/refund/ (which has no PIN UI of its own -- it just
    calls this on load and periodically on activity) keep the SAME idle
    clock alive for /pos/ to resume from later, rather than two
    independent client timers that could drift apart.

    Deliberately does NOT touch PosUnlockView's own PIN-matching logic,
    and does NOT change what get_pos_operator() (actual sale/refund/
    repayment creation) accepts -- that function still has no idle-
    staleness check of its own, same as before this view existed. Adding
    one there would change already-shipped sale/refund API behaviour,
    which was out of scope for what this fix asked for.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    IDLE_SECONDS = 20 * 60  # mirrors templates/pos.html's IDLE_LIMIT_MS (20 * 60 * 1000)

    def get(self, request, *args, **kwargs):
        operator_id = request.session.get('pos_operator_id')
        unlocked_at_raw = request.session.get('pos_operator_unlocked_at')
        if not operator_id or not unlocked_at_raw:
            return Response({'unlocked': False})

        unlocked_at = parse_datetime(unlocked_at_raw)
        if not unlocked_at or (timezone.now() - unlocked_at).total_seconds() > self.IDLE_SECONDS:
            request.session.pop('pos_operator_id', None)
            request.session.pop('pos_operator_unlocked_at', None)
            return Response({'unlocked': False})

        try:
            profile = UserProfile.objects.select_related('user').get(
                user_id=operator_id, user__is_staff=True, user__is_active=True,
            )
        except UserProfile.DoesNotExist:
            request.session.pop('pos_operator_id', None)
            request.session.pop('pos_operator_unlocked_at', None)
            return Response({'unlocked': False})

        request.session['pos_operator_unlocked_at'] = timezone.now().isoformat()
        return Response({
            'unlocked': True,
            'id': profile.user.id,
            'name': profile.user.get_full_name() or profile.user.username,
            'role': profile.role,
        })


class CustomerLookupView(APIView):
    """GET /api/v1/pos/customers/lookup/?phone=<number> — the checkout-time
    lookup staff use to find a credit customer. phone isn't unique (shared
    family phones happen), so this returns every match as a list, never a
    single object or a 404 -- an empty list just means "no match," which is
    the frontend's cue to show its own create-new-customer form next."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def get(self, request, *args, **kwargs):
        phone = request.query_params.get('phone', '').strip()
        if not phone:
            return Response({'status': 'error', 'message': 'phone is required.'}, status=400)
        customers = Customer.objects.filter(phone=phone)
        return Response(CustomerSerializer(customers, many=True).data)


class CustomerListCreateView(APIView):
    """GET/POST /api/v1/pos/customers/.

    GET powers the Repay Credit screen's customer table (name, nickname,
    phone, address, outstanding balance, and their most recent repayment
    amount/date, or null if they've never repaid) — every customer, not
    phone-filtered like CustomerLookupView above (that one's for the
    payment panel's credit-sale lookup, a separate flow this doesn't
    touch). phone isn't unique (shared family phones), so the Repay Credit
    screen does its own live substring filtering over this list client-side
    rather than hitting the server per keystroke.

    POST creates a new credit customer — unchanged from before. A fresh
    customer always starts at balance 0 (CreditTransaction rows only ever
    get created by an actual sale/repayment, never by this view)."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def get(self, request, *args, **kwargs):
        data = []
        for customer in Customer.objects.all():
            # -id as a tiebreaker: two repayments recorded in the same
            # request-handling instant can share an identical created_at
            # (auto_now_add's resolution), and id is the one field that's
            # guaranteed to break the tie in actual insertion order.
            last_repayment = (
                customer.credit_transactions
                .filter(transaction_type='repayment')
                .order_by('-created_at', '-id')
                .first()
            )
            data.append({
                'id': customer.id,
                'name': customer.name,
                'nickname': customer.nickname,
                'phone': customer.phone,
                'address': customer.address,
                'outstanding_balance': str(customer.outstanding_balance()),
                'last_repaid_amount': str(last_repayment.amount) if last_repayment else None,
                'last_repaid_at': last_repayment.created_at.isoformat() if last_repayment else None,
            })
        return Response(data)

    def post(self, request, *args, **kwargs):
        serializer = CustomerCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        customer = Customer.objects.create(**serializer.validated_data)
        return Response(CustomerSerializer(customer).data, status=status.HTTP_201_CREATED)


class CreditRepayView(APIView):
    """POST /api/v1/pos/credit/repay/ — records a उधारो repayment. The
    operator comes from request.session (see get_pos_operator() /
    PosUnlockView), not necessarily request.user, same reasoning as sale
    creation — never a client-supplied operator_id. Deliberately does not
    cap amount at the customer's current balance -- an overpayment is a
    real business situation (rounding, the customer paying off more than
    they technically owe), not a client error, so it's recorded exactly
    as entered rather than silently clamped."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def post(self, request, *args, **kwargs):
        serializer = CreditRepaySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            customer = Customer.objects.get(id=data['customer_id'])
        except Customer.DoesNotExist:
            return Response({'status': 'error', 'message': 'Customer not found.'}, status=400)

        try:
            operator_user = get_pos_operator(request)
        except POSSaleValidationError as e:
            return Response({'status': 'error', 'message': e.message}, status=e.status)

        transaction_row = CreditTransaction.objects.create(
            customer=customer,
            amount=data['amount'],
            transaction_type='repayment',
            recorded_by=operator_user,
        )
        return Response(
            {
                'status': 'ok',
                'id': transaction_row.id,
                'outstanding_balance': str(customer.outstanding_balance()),
            },
            status=status.HTTP_201_CREATED,
        )


class PosRefundLookupView(APIView):
    """GET /api/v1/pos/refunds/lookup/?sale_number=<...> — staff-only.
    Normalizes the sale number the same way create_pos_refund() will
    (trim/uppercase/add the 'POS-' prefix back if missing) so a barcode
    scan or a hand-typed number without the prefix still finds the sale.
    404 (not an empty list) for no match -- a sale number is unique, this
    isn't a phone-style multi-match lookup like CustomerLookupView above.

    Returns get_pos_sale_refund_info()'s shape directly (shop/views.py) --
    the SAME helper create_pos_refund() uses internally for its own
    allocation math, so what this shows as refundable can never drift
    from what a refund request will actually be allowed to do."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def get(self, request, *args, **kwargs):
        from shop.models import POSSale
        from shop.views import get_pos_sale_refund_info, normalize_sale_number

        raw = request.query_params.get('sale_number', '')
        sale_number = normalize_sale_number(raw)
        if not sale_number:
            return Response({'status': 'error', 'message': 'sale_number is required.'}, status=400)

        try:
            sale = POSSale.objects.select_related('cashier', 'customer').get(sale_number=sale_number)
        except POSSale.DoesNotExist:
            return Response(
                {'status': 'error', 'message': 'Sale not found. Check the sale number and try again.'},
                status=404,
            )

        return Response({'status': 'ok', **get_pos_sale_refund_info(sale)})


class PosRefundCreateView(APIView):
    """POST /api/v1/pos/refunds/ — staff-only, online-only (no offline
    queueing for refunds, per this feature's own spec). Delegates entirely
    to create_pos_refund() (shop/views.py), same thin-wrapper shape as
    POSSaleView.post() around create_pos_sale() -- all the actual
    validation, allocation math, stock movements, and credit-balance
    handling live there, not here."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def post(self, request, *args, **kwargs):
        from shop.views import create_pos_refund

        serializer = PosRefundCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            operator_user = get_pos_operator(request)
            refund, created = create_pos_refund(
                sale_number=data['sale_number'],
                selections=data['selections'],
                method=data['method'],
                reason=data['reason'],
                note=data.get('note', ''),
                operator_user=operator_user,
                client_refund_id=data['client_refund_id'],
            )
        except POSSaleValidationError as e:
            return Response({'status': 'error', 'message': e.message}, status=e.status)

        return Response(
            {
                'status': 'ok',
                'refund_number': refund.refund_number,
                'sale_number': refund.sale.sale_number,
                'total_amount': str(refund.total_amount),
                'method': refund.method,
                'reason': refund.reason,
                'created_at': refund.created_at.isoformat(),
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PosRefundRecentListView(APIView):
    """GET /api/v1/pos/refunds/recent/ — staff-only. The last 20 refunds
    site-wide (not scoped to any one sale), newest first -- backs the
    refund screen's own "Recent refunds" section (templates/pos_refund.html),
    for reprinting a slip without first having to know/re-enter which
    sale it was against."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStaffUser]

    def get(self, request, *args, **kwargs):
        from shop.models import Refund

        refunds = Refund.objects.select_related('sale', 'created_by').order_by('-created_at')[:20]
        return Response([{
            'refund_number': r.refund_number,
            'sale_number': r.sale.sale_number,
            'created_at': r.created_at.isoformat(),
            'total_amount': str(r.total_amount),
            'method': r.method,
            'created_by': r.created_by.get_full_name() or r.created_by.username,
        } for r in refunds])


# ─── WEBSITE ORDERS (public, guest checkout) ───────────────────

def _authenticate_optional(request):
    """Returns the authenticated User for a valid `Authorization: Token
    <key>` header, or None for a guest — including when the header is
    present but invalid/expired. Used instead of `authentication_classes`
    specifically so an invalid token degrades to a guest request rather
    than DRF's automatic 401 (the owner's rule: an invalid/expired token
    must never block a guest cart quote or guest checkout — treat it as
    a guest instead)."""
    if not request.META.get('HTTP_AUTHORIZATION'):
        return None
    try:
        result = TokenAuthentication().authenticate(request)
    except AuthenticationFailed:
        return None
    if result is None:
        return None
    user, _token = result
    return user


def _bundle_item_unit_label(product):
    """A short unit label for one combo-bundle item, e.g. "kg", "piece",
    "dozen" — derived the same way the Django offers page already does
    for its own combo cards (shop/views.py's `offers()` view): strip a
    leading "per " off `Product.price_unit` ("per kg" -> "kg"), falling
    back to "unit" if blank. One deliberate addition on top of that: for
    a fixed_weight (animal) product, BundleItem.quantity is always a
    weight (see that model's own docstring), so this always returns
    "kg" for one regardless of what `price_unit` happens to hold for
    that product — `price_unit` is mostly irrelevant for fixed_weight
    pricing (it's priced via ProductVariant, not product.price/price_unit
    at all), so it isn't a reliable signal there the way it is for every
    other pricing mode."""
    if product.pricing_mode == 'fixed_weight':
        return 'kg'
    return (product.price_unit or '').replace('per ', '').strip() or 'unit'


class PublicOffersListView(APIView):
    """GET /api/v1/offers/ — public, read-only, no auth. Live offers only
    (Offer.is_live()'s own condition, applied at the queryset level).
    Uses Offer.discounted_price() — the exact same function the POS uses
    via resolve_pos_offer_discount() — so the advertised numbers always
    match what a sale would actually charge.

    fixed_weight (animal) products: shown only if `product.price` is
    itself set, same as the existing Django offers page (shop/views.py's
    `offers` view) already does — most fixed_weight products price each
    animal individually via ProductVariant rows instead, which this list
    (like that page) doesn't discount. variable_weight products are
    shown with their per-unit `price_unit` discounted the same way as
    fixed_quantity — price_pos_cart_line() is what actually applies the
    discount per-unit-weight at cart/quote time, this list just previews
    that same per-unit rate.

    Combo bundles stay display-only here too, same as the Django offers
    page — no cart pricing for combos, WhatsApp hand-off only."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get(self, request, *args, **kwargs):
        now = timezone.now()
        live_offers = Offer.objects.filter(is_active=True, start_date__lte=now, end_date__gte=now)

        discount_offers = []
        for offer in live_offers.exclude(discount_type='combo'):
            for product in offer.get_products():
                if product.hide_from_website or not product.price or product.price <= 0:
                    continue
                offer_price = offer.discounted_price(product.price)
                if offer.discount_type == 'percent':
                    discount_percent = int(offer.discount_value)
                else:
                    discount_percent = int(round((float(offer.discount_value) / float(product.price)) * 100))
                discount_offers.append({
                    'id': product.id,
                    'slug': product.slug,
                    'name': product.name,
                    'image': product.main_image.url if product.main_image else None,
                    'original_price': str(product.price),
                    'offer_price': str(offer_price),
                    'discount_percent': discount_percent,
                    'price_unit': product.price_unit,
                    'is_available': product.is_available,
                    'offer_id': offer.id,
                    'offer_title': offer.title,
                    'end_date': offer.end_date,
                })

        combo_bundles = []
        for offer in live_offers.filter(discount_type='combo'):
            bundle_items = list(offer.bundle_items.select_related('product').all())
            if not bundle_items or any(bi.product.hide_from_website for bi in bundle_items):
                continue
            natural_total = offer.get_bundle_natural_total()
            bundle_price = offer.combo_price or natural_total
            savings_percent = 0
            if natural_total > 0:
                savings_percent = int(round((1 - (float(bundle_price) / float(natural_total))) * 100))
            items = [
                {
                    'name': bi.product.name,
                    'quantity': str(bi.quantity),
                    'unit': _bundle_item_unit_label(bi.product),
                }
                for bi in bundle_items
            ]
            combo_bundles.append({
                'id': offer.id,
                'title': offer.title,
                'description': offer.description,
                'banner_image': offer.banner_image.url if offer.banner_image else None,
                'items': items,
                'combo_price': str(bundle_price),
                'original_price': str(natural_total),
                'savings_percent': savings_percent,
                'end_date': offer.end_date,
                'whatsapp_message': f'Hello Angan Baari! I want to order the {offer.title} Bundle.',
            })

        return Response({'discount_offers': discount_offers, 'combo_bundles': combo_bundles})


class CartQuoteView(APIView):
    """POST /api/v1/cart/quote/ — public; token auth optional (see
    _authenticate_optional above). Body: {"lines": [{"product_id": ...,
    "weight": ..., "quantity": ..., "variant_id": ..., "selling_unit_id":
    ...}, ...]}. Never trusts any price from the caller — every line is
    priced here via quote_cart_line() (shop/views.py), which reuses
    price_pos_cart_line() so the rupee rounding exactly matches the POS,
    including for a `selling_unit_id` line (ProductSellingUnit's own
    independent price). Offer prices apply only when the caller is
    authenticated (the owner's rule); a guest gets normal prices plus
    `login_required_for_offers` when at least one line would have gotten
    an offer price if logged in. A line with an invalid/unavailable
    selling unit, or (variable_weight) an invalid weight, gets a per-line
    `error` instead of a price -- never raises, never fails other lines
    in the same request."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'cart_quote'

    def post(self, request, *args, **kwargs):
        input_serializer = CartQuoteInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        lines_in = input_serializer.validated_data['lines']

        user = _authenticate_optional(request)

        result_lines = []
        subtotal = Decimal('0')
        total_discount = Decimal('0')
        total = Decimal('0')
        offers_applied = False
        login_required_for_offers = False

        for line in lines_in:
            try:
                product = Product.objects.public().get(id=line.get('product_id'), is_available=True)
            except (Product.DoesNotExist, TypeError, ValueError):
                result_lines.append({'product_id': line.get('product_id'), 'error': 'Product not available.'})
                continue

            try:
                qty = max(1, int(line.get('quantity') or line.get('qty') or 1))
            except (TypeError, ValueError):
                qty = 1
            weight = line.get('weight')
            variant_id = line.get('variant_id')
            selling_unit_id = line.get('selling_unit_id')

            try:
                quote = quote_cart_line(
                    product=product, qty=qty, weight=weight, variant_id=variant_id, unit_id=selling_unit_id,
                    user_is_authenticated=user is not None,
                )
            except POSSaleValidationError as exc:
                result_lines.append({'product_id': product.id, 'error': str(exc)})
                continue

            if quote['offer_available'] and user is None:
                login_required_for_offers = True
            if quote['offer_id']:
                offers_applied = True

            subtotal += quote['normal_price']
            total_discount += quote['discount']
            total += quote['final_price']

            result_lines.append({
                'product_id': product.id,
                'weight': weight,
                'quantity': qty,
                'variant_id': variant_id,
                'selling_unit_id': quote['selling_unit_id'],
                'selling_unit_name': quote['selling_unit_name'],
                'normal_price': str(quote['normal_price']),
                'final_price': str(quote['final_price']),
                'discount': str(quote['discount']),
                'offer_id': quote['offer_id'],
                'offer_title': quote['offer_title'],
            })

        return Response({
            'lines': result_lines,
            'subtotal': str(subtotal),
            'total_discount': str(total_discount),
            'total': str(total),
            'offers_applied': offers_applied,
            'login_required_for_offers': login_required_for_offers,
        })


class OrderCreateView(APIView):
    """Public — matches current checkout() behavior (no login required).
    Calls create_order_inventory_movements(), which itself calls
    create_inventory_movements_from_snapshot(strict=False): bad lines are
    silently skipped rather than losing the whole order, same as the
    website.

    Offer pricing: every line is re-priced here via quote_cart_line(),
    same as CartQuoteView, and the result is stored additively on each
    cart_snapshot line (normal_price/final_price/discount/offer_id/
    offer_title) — no model change, no migration: cart_snapshot is
    already a JSONField, so this is new keys on an existing structure,
    not a new column. Any price in the request body is ignored outright
    (there never was one in this serializer's cart-line shape to begin
    with). Authentication is optional and never blocking — an invalid or
    expired token is treated as a guest (_authenticate_optional above),
    exactly like CartQuoteView, so a bad/stale token can never break
    guest checkout.

    Account linking (bug fix): when the request carries a valid token,
    order.user is set to that account -- ProductOrder has no email-
    verification step anywhere in this project, so an account's email is
    never trusted as proof it's the same person who typed a given email
    into this checkout form (they can legitimately differ). This is the
    ONLY way an order becomes "that user's order" for
    GET /api/v1/profile/orders/ -- there is deliberately no email-match
    fallback. A guest order (or one placed before this field existed)
    just has user=None, same as always.

    An optional `selling_unit_id` per line (fixed_quantity products only)
    prices that line by the ProductSellingUnit's own price instead of
    the base price -- see quote_cart_line()/price_pos_cart_line()
    (shop/views.py), which already supported this for the POS; nothing
    new was needed there. A selling unit that doesn't belong to the
    product, is unavailable, or (variable_weight lines) a weight below
    one weight_step/not a whole multiple of it, rejects just that one
    line -- reported additively in the response's `errors` list, cart
    and order creation proceed with whatever lines DID price
    successfully (same "one bad line never loses the whole order"
    philosophy this view already had for a missing product id)."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'orders'

    def post(self, request, *args, **kwargs):
        input_serializer = OrderCreateSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        data = input_serializer.validated_data

        user = _authenticate_optional(request)

        items_desc = []
        cart_snapshot = []
        line_errors = []
        subtotal = Decimal('0')
        total_discount = Decimal('0')
        total = Decimal('0')
        for line in data['cart']:
            try:
                product = Product.objects.public().get(id=line.get('product_id'), is_available=True)
            except (Product.DoesNotExist, TypeError, ValueError):
                continue

            try:
                qty = max(1, int(line.get('qty') or 1))
            except (TypeError, ValueError):
                qty = 1
            # Defence in depth: OrderCreateSerializer already caps qty, but
            # never let an over-cap quantity reach pricing/stock deduction
            # even if that validation is ever bypassed or loosened.
            if qty > MAX_LINE_QTY:
                return Response(
                    {'status': 'error', 'message': f'Quantity per item cannot exceed {MAX_LINE_QTY}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            weight = line.get('weight')
            variant_id = line.get('variant_id')
            selling_unit_id = line.get('selling_unit_id')

            # A selling unit that doesn't belong to this product/is
            # unavailable, or (variable_weight) a weight below one
            # weight_step or not a whole multiple of it, REJECTS the
            # line outright -- same "bad line, not a bad order" handling
            # as a missing product above, just reported in `line_errors`
            # (additive) instead of silently vanishing, since unlike a
            # bad product id this is something the shopper could actually
            # fix and retry.
            try:
                quote = quote_cart_line(
                    product=product, qty=qty, weight=weight, variant_id=variant_id, unit_id=selling_unit_id,
                    user_is_authenticated=user is not None,
                )
            except POSSaleValidationError as exc:
                line_errors.append({'product_id': product.id, 'error': str(exc)})
                continue

            snapshot_line = {
                'product_id': product.id, 'weight': weight, 'qty': qty, 'variant_id': variant_id,
                'unit_id': quote['selling_unit_id'],  # read by create_inventory_movements_from_snapshot() for stock deduction -- untouched, existing key name
                'selling_unit_id': quote['selling_unit_id'],
                'selling_unit_name': quote['selling_unit_name'],
                'normal_price': str(quote['normal_price']),
                'final_price': str(quote['final_price']),
                'discount': str(quote['discount']),
                'offer_id': quote['offer_id'],
                'offer_title': quote['offer_title'],
            }
            subtotal += quote['normal_price']
            total_discount += quote['discount']
            total += quote['final_price']

            cart_snapshot.append(snapshot_line)
            items_desc.append(f"{product.name} ({weight}kg) x{qty}" if weight else f"{product.name} x{qty}")

        if not cart_snapshot:
            return Response(
                {'status': 'error', 'message': 'No valid items in cart.', 'errors': line_errors},
                status=400,
            )

        order = ProductOrder.objects.create(
            name=data['name'],
            email=data['email'],
            phone=data.get('phone', ''),
            address=data.get('address', ''),
            product_interest=', '.join(items_desc),
            message=data.get('message', ''),
            cart_snapshot=cart_snapshot,
            user=user,
        )
        create_order_inventory_movements(order, 'sale')

        try:
            send_order_received_email(order)
        except Exception:
            pass

        return Response(
            {
                'status': 'ok', 'order_number': order.order_number, 'id': order.id,
                'pricing_summary': {
                    'subtotal': str(subtotal), 'total_discount': str(total_discount), 'total': str(total),
                },
                'errors': line_errors,
            },
            status=status.HTTP_201_CREATED,
        )


class OrderDetailView(APIView):
    """Public. Returns the full order (name/email/phone/address/
    cart_snapshot) only when the caller proves ownership via
    ?token=<cancel_token> — the same secret already emailed to the
    customer on send_order_received_email and used by the existing
    /cancel/<token>/ link. Without a matching token, falls back to the
    status-only fields (order_number/status/ordered_at/product_interest),
    so a bare guessable integer id can never be used to enumerate other
    customers' PII."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get(self, request, pk, *args, **kwargs):
        try:
            order = ProductOrder.objects.get(pk=pk)
        except ProductOrder.DoesNotExist:
            return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

        token = request.query_params.get('token', '')
        if token and order.cancel_token and secrets.compare_digest(token, order.cancel_token):
            serializer = OrderDetailSerializer(order)
        else:
            serializer = OrderStatusSerializer(order)
        return Response(serializer.data)


# ─── AUTH (token-based) ─────────────────────────────────────────
# DRF's TokenAuthentication (rest_framework.authtoken) is already installed
# and is this project's existing pattern for API-boundary auth — it's what
# ABMS authenticates with at /api/inventory/movements/. Reusing it here
# (one token per user instead of one per integration) means these endpoints
# work cross-origin from the Vercel frontend over a plain Authorization
# header, with no session cookies involved at all — so none of the
# SESSION_COOKIE_SAMESITE/SECURE/CSRF_TRUSTED_ORIGINS changes drafted (and
# held back) during the Phase 2 guest-checkout work are needed. Those
# settings remain completely untouched.
#
# The traditional site's own session-based /account/ login is completely
# separate and unaffected: a user can be logged into the Django site via a
# session cookie AND hold a separate API token at the same time, same as
# any user with both a browser session and a personal access token.

def _serialize_user(user):
    return {
        'id': user.id,
        'name': user.get_full_name() or user.first_name,
        'email': user.email,
    }


class SignupView(APIView):
    """POST /api/v1/auth/signup/ — creates a real auth.User row via
    User.objects.create_user(), same as shop/auth_views.signup(): username
    is the email, name is split into first/last, and the same welcome email
    is sent (best-effort — send_resend_email already swallows its own
    errors). Returns a token immediately, same as the traditional flow logs
    the new user straight in rather than requiring a separate login step."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_signup'

    def post(self, request, *args, **kwargs):
        serializer = SignupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        name = data['name'].strip()
        parts = name.split()
        first_name = parts[0] if parts else ''
        last_name = ' '.join(parts[1:]) if len(parts) > 1 else ''

        user = User.objects.create_user(
            username=data['email'],
            email=data['email'],
            password=data['password'],
            first_name=first_name,
            last_name=last_name,
        )
        token, _ = Token.objects.get_or_create(user=user)

        send_resend_email(
            to=data['email'],
            subject='🌿 Welcome to Angan Baari!',
            body=f'''नमस्ते {first_name}! 🌿

Welcome to Angan Baari (आँगन बारी)!

Your account has been created successfully.
You can now track your orders and shop easily.

🛒 Start shopping:
https://anganbaari.pythonanywhere.com/shop/

📱 Questions? WhatsApp us:
https://wa.me/9779821497981

With love,
Angan Baari Team 🌱
Bhulka Danda, Rupandehi, Nepal''',
        )

        return Response(
            {'token': token.key, 'user': _serialize_user(user)},
            status=status.HTTP_201_CREATED,
        )


class LoginView(APIView):
    """POST /api/v1/auth/login/ — same authenticate(username=email,
    password=...) call as shop/auth_views.login_view(). No "remember me"
    concept here (that's a session-expiry setting; tokens don't expire on
    their own) — the frontend decides how long to keep the token."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_login'

    def post(self, request, *args, **kwargs):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data['user']
        token, _ = Token.objects.get_or_create(user=user)
        return Response({'token': token.key, 'user': _serialize_user(user)})


class LogoutView(APIView):
    """POST /api/v1/auth/logout/ — deletes the presented token so it can't
    be reused (unlike a session cookie, a token doesn't expire by itself on
    logout unless invalidated explicitly)."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        request.auth.delete()
        return Response({'status': 'ok'})


class PasswordResetRequestView(APIView):
    """POST /api/v1/auth/password-reset/ — same signed-token scheme as
    shop/auth_views.forgot_password() (shop/password_reset.py: signed,
    1-hour expiry, single-use via the password-hash fingerprint), so a
    token minted here can be completed via either this API or the
    traditional /account/reset-password/<token>/ page, and vice versa.
    Always responds the same way regardless of whether the email matched
    an account, same anti-enumeration behavior as the traditional view.

    The emailed link points at FRONTEND_BASE_URL (the Next.js app) rather
    than the traditional site's own reset page, since this endpoint exists
    for that frontend — see settings.py. That frontend's
    /reset-password/[token] route was built in the Phase 3 (Auth) frontend
    work and confirmed end-to-end against this endpoint."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_password_reset'

    def post(self, request, *args, **kwargs):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email']

        user = User.objects.filter(email__iexact=email).first()
        if user:
            token = make_password_reset_token(user)
            reset_link = f'{settings.FRONTEND_BASE_URL}/reset-password/{token}/'
            send_resend_email(
                to=email,
                subject='🔑 Reset Your Password — Angan Baari',
                body=f'''नमस्ते {user.first_name}! 🌿

You requested a password reset for your Angan Baari account.

Click the link below to reset your password:
{reset_link}

This link expires in 1 hour.

If you did not request this, please ignore this email.

Angan Baari Team 🌱''',
            )

        return Response({
            'status': 'ok',
            'message': 'If an account exists with that email, a reset link has been sent.',
        })


class PasswordResetConfirmView(APIView):
    """POST /api/v1/auth/password-reset-confirm/ — completes a reset
    started by either this API or the traditional forgot-password page
    (same signed token). Does not log the user in afterward (matching
    reset_password()'s own behavior of sending them back to log in).
    Revokes the user's API token: resetting the password is the standard
    recovery action for a leaked token, so the old token must not
    survive it."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_password_reset'

    def post(self, request, *args, **kwargs):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        user = User.objects.get(id=data['user_id'])
        user.set_password(data['password'])
        user.save()
        # The signed token is single-use by construction (its password
        # fingerprint no longer matches); revoke the API token too.
        Token.objects.filter(user=user).delete()

        return Response({'status': 'ok', 'message': 'Password reset successfully.'})


# ─── PROFILE PAGE (token-authenticated) ─────────────────────────
# Backs the Next.js Profile page (Phase 4). "My orders" is matched by the
# `user` FK on ProductOrder (added for the account-linking bug fix below),
# never by email -- this project has no email-verification step, so an
# account's email is never trusted as proof it's the same person who
# placed a given order (see OrderCreateView's docstring). Coupon has no
# per-user relation either, so /coupons/ is the same global
# get_live_coupons() list the public offers() page and the traditional
# profile page's "My Coupons" section already show everyone.

class ProfileOrderListView(generics.ListAPIView):
    """GET /api/v1/profile/orders/ -- orders linked to this account via
    `user` only (set at creation time by OrderCreateView when the request
    carried a valid token). An order placed before that field existed, or
    placed as a guest, has user=None and will never appear here -- link it
    to the right account by hand in admin if needed (no email-match
    fallback is used or intended). Excludes anything the customer has
    hidden via POST .../hide/ (hidden_by_customer=True) -- still a real
    row in the database and still visible in admin, just not here."""

    serializer_class = OrderHistorySerializer
    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return ProductOrder.objects.filter(
            user=self.request.user, hidden_by_customer=False,
        ).order_by('-ordered_at')


class OrderHideView(APIView):
    """POST /api/v1/profile/orders/<pk>/hide/ -- "remove from history" for
    the customer's own Delivered/Cancelled orders. Ownership is by `user`
    only (see ProfileOrderListView) -- a pk belonging to another account's
    order 404s, same as it not existing. Only ever sets
    hidden_by_customer=True: never deletes the order, its
    InventoryMovement rows, or anything else. Restricted to Delivered/
    Cancelled orders -- hiding a still-pending/confirmed order would make
    an order a customer is actively waiting on disappear from their own
    view, which isn't what "history" cleanup means here."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk, *args, **kwargs):
        order = get_object_or_404(ProductOrder, pk=pk, user=request.user)

        if order.status not in ('delivered', 'cancelled'):
            return Response(
                {'status': 'error', 'message': 'Only Delivered or Cancelled orders can be removed from history.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        order.hidden_by_customer = True
        order.save(update_fields=['hidden_by_customer'])
        return Response({'status': 'ok'})


class OrderCancelView(APIView):
    """POST /api/v1/orders/<pk>/cancel/ -- ownership proven by the caller's
    token + a matching ProductOrder.user (same scoping as
    ProfileOrderListView; previously matched by email, changed as part of
    the account-linking bug fix -- see OrderCreateView's docstring for
    why email was never safe to rely on here), not by the emailed
    cancel_token -- that flow stays at the existing /cancel/<token>/ page
    and OrderDetailView's ?token= gate, both untouched. A pk belonging to
    another user's order (or one with no `user` linked at all, e.g. a
    pre-fix or guest order) 404s, same as it not existing -- this view
    never reveals whether the id exists at all to a non-owner. Mirrors
    cancel_order()'s two rejection states from cancel.html: already
    cancelled, and the 30-minute window expired."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk, *args, **kwargs):
        order = get_object_or_404(ProductOrder, pk=pk, user=request.user)

        if order.status == 'cancelled':
            return Response(
                {'status': 'error', 'message': 'This order has already been cancelled.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not order.can_cancel():
            return Response(
                {'status': 'error', 'message': 'The 30-minute cancellation window for this order has expired.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        order.status = 'cancelled'
        order.save()
        ensure_order_cancellation_stock_returned(order)
        send_order_cancelled_email(order)

        return Response({'status': 'ok', 'order': OrderHistorySerializer(order).data})


class OrderReorderView(APIView):
    """POST /api/v1/orders/<pk>/reorder/ -- the traditional reorder() view
    adds straight into the session cart; the Next.js cart is client-side
    localStorage (lib/cart.ts), so this resolves the same per-line rules
    reorder() uses (skip a product that's gone/unavailable, always skip
    fixed_weight -- each listing is one unique animal, unlikely to still be
    around -- snap variable_weight to the nearest step) and hands back
    resolved product+weight+qty per line for the frontend to call its own
    addItem(product, {weight, qty}) with, instead of mutating a cart here.
    Ownership by `user`, not email -- see OrderCancelView above."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk, *args, **kwargs):
        order = get_object_or_404(ProductOrder, pk=pk, user=request.user)

        if not order.cart_snapshot:
            return Response(
                {
                    'status': 'error',
                    'message': "This order can't be reordered — it was placed before this feature existed.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        items = []
        skipped_count = 0

        for line in order.cart_snapshot:
            try:
                product = Product.objects.public().get(id=line.get('product_id'), is_available=True)
            except (Product.DoesNotExist, TypeError, ValueError):
                skipped_count += 1
                continue

            if product.pricing_mode == 'fixed_weight':
                skipped_count += 1
                continue

            try:
                qty = max(1, int(line.get('qty') or 1))
            except (TypeError, ValueError):
                qty = 1

            if product.pricing_mode == 'variable_weight':
                step = product.weight_step or '0.50'
                weight_str = format_weight(line.get('weight') or step, step)
                qty_to_add = 1  # each variable-weight line is one weight-slice, same as reorder()
            else:  # fixed_quantity
                weight_str = None
                qty_to_add = qty

            items.append({
                'product': ProductSerializer(product).data,
                'weight': weight_str,
                'qty': qty_to_add,
            })

        response = {'status': 'ok', 'items': items, 'skipped_count': skipped_count}
        if not items:
            response['message'] = 'None of the items from this order are available to reorder right now.'
        return Response(response)


class WishlistListView(generics.ListAPIView):
    """GET /api/v1/wishlist/ -- same Wishlist rows profile() passes to
    profile.html's wishlist section."""

    serializer_class = WishlistItemSerializer
    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Wishlist.objects.filter(user=self.request.user).select_related('product', 'variant')


class WishlistToggleView(APIView):
    """POST /api/v1/wishlist/toggle/ -- mirrors wishlist_toggle() exactly,
    with product_id/variant_id in the body instead of the URL path (this is
    a flat endpoint, not /wishlist/toggle/<id>/)."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        serializer = WishlistToggleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        product = get_object_or_404(Product, id=data['product_id'])
        existing = Wishlist.objects.filter(user=request.user, product=product).first()
        if existing:
            existing.delete()
            is_saved = False
        else:
            variant = None
            if product.pricing_mode == 'fixed_weight':
                variant_id = data.get('variant_id')
                if variant_id:
                    variant = product.variants.filter(id=variant_id, is_available=True).first()
                if not variant:
                    available = sorted(product.available_variants(), key=lambda v: v.total_price())
                    variant = available[0] if available else None
            Wishlist.objects.create(user=request.user, product=product, variant=variant)
            is_saved = True

        return Response({'status': 'ok', 'is_saved': is_saved})


class WishlistSetVariantView(APIView):
    """POST /api/v1/wishlist/set-variant/ -- mirrors wishlist_set_variant()
    exactly, including the 400 when the requested size is no longer
    available (and the 404 when this product was never wishlisted at all --
    wishlist_set_variant() uses get_object_or_404 the same way)."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        serializer = WishlistSetVariantSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        product = get_object_or_404(Product, id=data['product_id'])
        wishlist_item = get_object_or_404(Wishlist, user=request.user, product=product)

        variant = product.variants.filter(id=data['variant_id'], is_available=True).first()
        if not variant:
            return Response(
                {'status': 'error', 'message': 'That size is no longer available'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        wishlist_item.variant = variant
        wishlist_item.save(update_fields=['variant'])
        return Response({
            'status': 'ok',
            'weight': f"{variant.weight:.2f}",
            'price': str(variant.total_price()),
        })


class WishlistMoveToCartView(APIView):
    """POST /api/v1/wishlist/move-to-cart/ -- doesn't touch any server-side
    cart (the Next.js cart is client-side localStorage, see lib/cart.ts).
    Resolves which variant applies using the same fixed_weight defaulting
    resolve_cart_line() uses, then removes the wishlist row -- matching
    wishlist_move_to_cart()'s "claimed once it's in the cart" behavior --
    and leaves it to the frontend to call its own addItem(product,
    {variant}), which builds the identical cart line resolve_cart_line()
    would. variable_weight/fixed_quantity products get variant: null; the
    traditional wishlist UI never sends a weight/quantity for those modes
    either, so both sides default the same way (one step / one unit) inside
    addItem() itself. Also mirrors wishlist_move_to_cart()'s unconditional
    delete -- calling this for a product never actually wishlisted is a
    no-op on the Wishlist side, not a 404."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        serializer = WishlistMoveToCartSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        product = get_object_or_404(Product, id=data['product_id'])

        variant = None
        if product.pricing_mode == 'fixed_weight':
            variant_id = data.get('variant_id')
            if variant_id:
                variant = product.variants.filter(id=variant_id, is_available=True).first()
            if not variant:
                available = sorted(product.available_variants(), key=lambda v: v.total_price())
                variant = available[0] if available else None

        Wishlist.objects.filter(user=request.user, product=product).delete()

        return Response({
            'status': 'ok',
            'product': ProductSerializer(product).data,
            'variant': ProductVariantSerializer(variant).data if variant else None,
        })


class CouponListView(generics.ListAPIView):
    """GET /api/v1/coupons/ -- the same global get_live_coupons() list the
    public offers() page and the traditional profile page's "My Coupons"
    section already show every visitor/user identically; there is no
    per-user coupon relation to filter by (see Coupon model)."""

    serializer_class = CouponSerializer
    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return get_live_coupons()


class ProfileUpdateView(APIView):
    """PATCH /api/v1/profile/ -- matches edit_profile() exactly: only name
    and email are editable, and changing email also changes username since
    signup uses email as username (see SignupView / shop/auth_views.signup())."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, *args, **kwargs):
        serializer = ProfileUpdateSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        user = request.user
        parts = data['name'].split()
        user.first_name = parts[0]
        user.last_name = ' '.join(parts[1:]) if len(parts) > 1 else ''
        user.email = data['email']
        user.username = data['email']
        user.save()

        return Response({'status': 'ok', 'user': _serialize_user(user)})


class ChangePasswordView(APIView):
    """POST /api/v1/profile/change-password/ -- validation matches
    change_password()'s PasswordChangeForm (correct old password, new1==
    new2, Django's full password-validator chain). Rotates the caller's
    API token (old token deleted, new one returned in the response as
    'token' for the frontend to store): a DRF token isn't derived from
    the password hash, so without this a leaked token would survive the
    password change that was meant to lock it out."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        serializer = ChangePasswordSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        user = request.user
        user.set_password(serializer.validated_data['new_password1'])
        user.save()
        Token.objects.filter(user=user).delete()
        token = Token.objects.create(user=user)

        return Response({
            'status': 'ok', 'message': 'Password changed successfully.',
            'token': token.key,
        })


# ─── REPORTS DASHBOARD (staff, owner/manager role only) ──────────────
#
# Read-only throughout: every view below is GET-only and every number
# comes from shop/reports.py, which only ever reads POSSale/ProductOrder/
# CreditTransaction/InventoryMovement -- nothing here can affect the POS,
# checkout, or the inventory ledger. See shop/reports.py's module
# docstring for the metric definitions (POS-only revenue, estimated
# product/category revenue, no profit/margin) and CLAUDE.md's Reports
# section for the endpoint-to-tab mapping.

def _csv_response(rows, fieldnames, filename):
    """CSV with a UTF-8 BOM prefix so Excel renders Devanagari/Nepali
    names correctly instead of mangling them -- Excel's CSV importer
    guesses encoding from a BOM, and silently assumes a legacy codepage
    without one."""
    from django.http import HttpResponse

    buffer = io.StringIO()
    buffer.write('﻿')
    writer = csv.DictWriter(buffer, fieldnames=fieldnames, extrasaction='ignore')
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    response = HttpResponse(buffer.getvalue(), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _parse_page_params(request):
    """(page, page_size) from query params, clamped/defaulted rather than
    ever raising -- a malformed ?page=abc shouldn't 500, it should just
    fall back to page 1."""
    try:
        page = max(1, int(request.query_params.get('page', 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(max(1, int(request.query_params.get('page_size', 50))), 200)
    except (TypeError, ValueError):
        page_size = 50
    return page, page_size


class BaseReportView(APIView):
    """Shared param parsing for every /api/v1/reports/* endpoint: start,
    end, channel, granularity, compare, payment_type, customer_type,
    operator -- all optional, all validated by shop/reports.py (which
    raises ReportValidationError, translated here into a 400 with a
    clear message, never a 500).

    filters_applicable on each response says whether payment_type/
    customer_type/operator were actually used for that endpoint's
    numbers -- False for Credit/Inventory/Online Orders (see
    shop/reports.py's SaleFilters comment for why), True elsewhere."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsOwnerOrManager]
    filters_applicable = True

    def parse_params(self, request):
        params = request.query_params
        start_date, end_date = reports_lib.resolve_date_range(params.get('start'), params.get('end'))
        channel = reports_lib.parse_channel(params.get('channel'))
        granularity = reports_lib.parse_granularity(params.get('granularity'))
        compare = params.get('compare') == 'true'
        filters = reports_lib.parse_sale_filters(params)
        return start_date, end_date, channel, granularity, compare, filters

    def get(self, request, *args, **kwargs):
        try:
            start_date, end_date, channel, granularity, compare, filters = self.parse_params(request)
        except reports_lib.ReportValidationError as exc:
            return Response({'status': 'error', 'message': exc.message}, status=400)
        if not self.filters_applicable:
            filters = reports_lib.NO_FILTERS
        response = self.build_response(request, start_date, end_date, channel, granularity, compare, filters)
        if isinstance(response, Response):
            response.data['filters_applicable'] = self.filters_applicable
        return response


class ReportSummaryView(BaseReportView):
    """GET /api/v1/reports/summary/ -- the Overview tab: KPI cards (with
    deltas when compare=true), alerts strip, top-5 products, channel
    split, payment mix, and the sales-over-time series."""

    def build_response(self, request, start_date, end_date, channel, granularity, compare, filters):
        data = reports_lib.get_summary(start_date, end_date, channel, compare, granularity=granularity, filters=filters)
        data['range'] = {'start': start_date.isoformat(), 'end': end_date.isoformat()}
        return Response(data)


class ReportSalesTrendView(BaseReportView):
    """GET /api/v1/reports/sales-trend/ -- the Sales tab: the trend line
    (+ previous-period dashed line when compare=true), by-hour / by-
    day-of-week bars, the paginated recent-sales table, and the
    sales-by-operator table. ?export=csv on this endpoint exports the
    recent-sales table (not the chart series)."""

    def build_response(self, request, start_date, end_date, channel, granularity, compare, filters):
        trend = reports_lib.get_sales_trend(start_date, end_date, granularity, compare=compare, filters=filters)
        by_operator = reports_lib.get_sales_by_operator(start_date, end_date, filters)

        if request.query_params.get('export') == 'csv':
            page = 1
            all_rows = []
            while True:
                chunk = reports_lib.get_recent_sales(start_date, end_date, page, 500, filters)
                for r in chunk['results']:
                    all_rows.append({
                        'sale_number': r['sale_number'], 'date_time': r['created_at'],
                        'customer': r['customer'] or '', 'operator': r['operator'], 'total': r['total'],
                        'payments': '; '.join(f"{p['method']}: {p['amount']}" for p in r['payments']),
                    })
                if page * 500 >= chunk['count']:
                    break
                page += 1
            return _csv_response(
                all_rows, ['sale_number', 'date_time', 'customer', 'operator', 'total', 'payments'],
                'sales.csv',
            )

        page, page_size = _parse_page_params(request)
        recent_sales = reports_lib.get_recent_sales(start_date, end_date, page, page_size, filters)
        return Response({
            'trend': trend, 'by_operator': by_operator, 'recent_sales': recent_sales,
            'range': {'start': start_date.isoformat(), 'end': end_date.isoformat()},
        })


class ReportPaymentsView(BaseReportView):
    """GET /api/v1/reports/payments/ -- payment-method mix by amount,
    used by the Overview doughnut (also embedded in /summary/, exposed
    standalone for a drill-down or a dedicated chart elsewhere)."""

    def build_response(self, request, start_date, end_date, channel, granularity, compare, filters):
        return Response({
            'payment_mix': reports_lib.get_payment_mix(start_date, end_date, filters),
            'range': {'start': start_date.isoformat(), 'end': end_date.isoformat()},
        })


class ReportProductsView(BaseReportView):
    """GET /api/v1/reports/products/ -- the Products tab: top products
    (revenue-or-quantity via ?by=), category breakdown, the full product
    table with trend, slow movers, and offers/coupons performance.
    ?export=csv exports the full product table."""

    def build_response(self, request, start_date, end_date, channel, granularity, compare, filters):
        if request.query_params.get('export') == 'csv':
            rows = reports_lib.get_product_table(start_date, end_date, compare=False, filters=filters)
            csv_rows = [
                {
                    'product': r['name'], 'qty': r['qty'], 'weight_kg': r['weight_kg'],
                    'revenue_est': r['revenue_est'], 'share_pct': r['share_pct'],
                }
                for r in rows
            ]
            return _csv_response(
                csv_rows, ['product', 'qty', 'weight_kg', 'revenue_est', 'share_pct'], 'products.csv',
            )

        by = request.query_params.get('by', 'revenue')
        if by not in ('revenue', 'quantity'):
            return Response({'status': 'error', 'message': "'by' must be 'revenue' or 'quantity'."}, status=400)
        return Response({
            'top_products': reports_lib.get_top_products(start_date, end_date, limit=10, by=by, filters=filters),
            'category_breakdown': reports_lib.get_category_breakdown(start_date, end_date, filters),
            'product_table': reports_lib.get_product_table(start_date, end_date, compare=compare, filters=filters),
            'slow_movers': reports_lib.get_slow_movers(start_date, end_date, filters),
            'offers_performance': reports_lib.get_offers_performance(start_date, end_date, filters),
            'range': {'start': start_date.isoformat(), 'end': end_date.isoformat()},
        })


class ReportCreditView(BaseReportView):
    """GET /api/v1/reports/credit/ -- the Credit (उधारो) tab: KPI cards,
    the given-vs-repaid trend, ageing buckets, and the sortable customer
    table. ?export=csv exports the customer table. Customer names/phones
    only ever appear here and in the Sales tab's recent-sales table, to
    the same owner/manager-only audience this whole view is gated to.

    payment_type/customer_type/operator filters do NOT apply here -- this
    whole tab IS the credit slice already, and credit_transactions have
    no payment-method or operator concept of their own."""

    filters_applicable = False

    def build_response(self, request, start_date, end_date, channel, granularity, compare, filters):
        buckets, customers = reports_lib.get_credit_ageing_and_customers()

        if request.query_params.get('export') == 'csv':
            return _csv_response(
                customers,
                ['name', 'phone', 'balance', 'last_purchase', 'last_repayment', 'age_days', 'age_bucket'],
                'credit_customers.csv',
            )

        return Response({
            'kpis': reports_lib.get_credit_summary(start_date, end_date, compare),
            'trend': reports_lib.get_credit_trend(start_date, end_date, granularity),
            'ageing_buckets': buckets,
            'customers': customers,
            'range': {'start': start_date.isoformat(), 'end': end_date.isoformat()},
        })


class ReportInventoryView(BaseReportView):
    """GET /api/v1/reports/inventory/ -- the Inventory tab: current
    stock per product (fixed-weight shows "animals available", matching
    the admin), the low-stock list, movements-by-type for the period, and
    the waste/loss table. ?export=csv exports the current-stock table.

    payment_type/customer_type/operator filters do NOT apply -- the
    inventory ledger has no payment-method, customer, or operator
    concept (harvest/waste/adjustment movements aren't sales at all)."""

    filters_applicable = False

    def build_response(self, request, start_date, end_date, channel, granularity, compare, filters):
        stock_table = reports_lib.get_current_stock_table()

        if request.query_params.get('export') == 'csv':
            return _csv_response(
                stock_table, ['name', 'pricing_mode', 'stock', 'unit', 'low_stock'], 'inventory.csv',
            )

        return Response({
            'stock_table': stock_table,
            'low_stock': [r for r in stock_table if r['low_stock']],
            'movements_by_type': reports_lib.get_movements_by_type(start_date, end_date),
            'waste': reports_lib.get_waste_table(start_date, end_date),
            'range': {'start': start_date.isoformat(), 'end': end_date.isoformat()},
        })


class ReportOrdersView(BaseReportView):
    """GET /api/v1/reports/orders/ -- the Online Orders tab: counts by
    status, orders over time, and the paginated recent-orders table (each
    row links to its admin change page client-side using its id).
    ?export=csv exports the recent-orders table.

    payment_type/customer_type/operator filters do NOT apply -- an
    online order has no POS payment method or operator at all."""

    filters_applicable = False

    def build_response(self, request, start_date, end_date, channel, granularity, compare, filters):
        if request.query_params.get('export') == 'csv':
            page = 1
            all_rows = []
            while True:
                chunk = reports_lib.get_recent_orders(start_date, end_date, page, 500)
                all_rows.extend(chunk['results'])
                if page * 500 >= chunk['count']:
                    break
                page += 1
            return _csv_response(
                all_rows, ['order_number', 'name', 'status', 'product_interest', 'ordered_at'], 'orders.csv',
            )

        page, page_size = _parse_page_params(request)
        return Response({
            'by_status': reports_lib.get_orders_by_status(start_date, end_date),
            'over_time': reports_lib.get_orders_over_time(start_date, end_date, granularity),
            'recent_orders': reports_lib.get_recent_orders(start_date, end_date, page, page_size),
            'range': {'start': start_date.isoformat(), 'end': end_date.isoformat()},
        })


class ReportAlertsView(APIView):
    """GET /api/v1/reports/alerts/ -- the full Alerts section. Not
    date-range-scoped by the filter bar: every alert here is a "right
    now" state (current stock, current credit balances, orders pending
    as of now, a lookback window fixed in shop/reports.py's own
    constants), same reasoning as the Target card."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsOwnerOrManager]

    def get(self, request, *args, **kwargs):
        return Response(reports_lib.get_alerts_detailed())


class ReportTargetView(APIView):
    """GET /api/v1/reports/target/ -- the sidebar Revenue Target card.
    Not date-range-scoped by the filter bar at all (the target's own
    period is what matters), so this deliberately does NOT extend
    BaseReportView."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsOwnerOrManager]

    def get(self, request, *args, **kwargs):
        return Response(reports_lib.get_target_progress())


class ReportFilterOptionsView(APIView):
    """GET /api/v1/reports/filter-options/ -- populates the operator
    filter dropdown. Staff who have never rung up a POS sale aren't
    listed -- there'd be nothing to filter by selecting them."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsOwnerOrManager]

    def get(self, request, *args, **kwargs):
        operators = (
            POSSale.objects.select_related('cashier').order_by('cashier__first_name')
            .values('cashier_id', 'cashier__username', 'cashier__first_name', 'cashier__last_name')
            .distinct()
        )
        seen = {}
        for o in operators:
            if o['cashier_id'] in seen:
                continue
            name = f"{o['cashier__first_name']} {o['cashier__last_name']}".strip() or o['cashier__username']
            seen[o['cashier_id']] = {'id': o['cashier_id'], 'name': name}
        return Response({'operators': sorted(seen.values(), key=lambda r: r['name'])})


def _decimalize(value):
    """Recursively turns every Decimal in a dict/list/tuple structure into
    a float, and every date into its ISO string -- the one place
    pl_report.py's Decimal-only output crosses the JSON boundary, same
    "float only at serialization, never before" convention shop/reports.py
    itself already uses (e.g. ReportSummaryView's delta_info())."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _decimalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_decimalize(v) for v in value]
    return value


class ReportPLView(APIView):
    """GET /api/v1/reports/pl/ -- the Profit & Loss tab. Owner/manager
    only, same gate as every other Reports endpoint. Unlike BaseReportView's
    subclasses, this is B.S.-period-shaped, not channel/granularity/
    compare/filters-shaped -- P&L is POS-only and always covers every
    channel, so none of those params apply here.

    Accepts exactly one of:
      - ?from=YYYY-MM-DD&to=YYYY-MM-DD        -- a plain A.D. custom range
      - ?bs_year=YYYY&bs_month=M               -- one B.S. month
      - ?bs_year=YYYY (bs_month omitted)       -- the full B.S. calendar year
      - ?fiscal_year=YYYY                      -- the B.S. fiscal year
                                                   starting Shrawan of that year
    Plus optional ?export=csv (the by-cost-centre table). NOT ?format=csv --
    DRF's content negotiation reserves the 'format' query param for itself
    (DefaultContentNegotiation.filter_renderers() raises Http404 before this
    view's own get() even runs if it's given a format it has no renderer
    for), so this endpoint follows the exact same ?export=csv convention
    every other CSV-exporting view in this file already uses, instead of
    the plain ?format=csv a first draft of this endpoint tried.

    Defaults to the current B.S. month when nothing is given (same
    "today"-relative default spirit as resolve_date_range() elsewhere in
    this module, just expressed in B.S. since this endpoint has no A.D.
    concept at all on the dashboard side).

    build_pl() itself only ever reads POSSale/POSSaleLine/
    InventoryMovement/CostEntry/FarmAsset/CostCentreProduct -- see its own
    module docstring. Nothing here writes anything."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsOwnerOrManager]

    def _resolve_range(self, params):
        if params.get('from') or params.get('to'):
            if not params.get('from') or not params.get('to'):
                raise reports_lib.ReportValidationError("Both 'from' and 'to' are required together.")
            try:
                date_from = date.fromisoformat(params['from'])
                date_to = date.fromisoformat(params['to'])
            except ValueError:
                raise reports_lib.ReportValidationError("'from'/'to' must be dates in YYYY-MM-DD format.")
            if date_from > date_to:
                raise reports_lib.ReportValidationError("'from' must not be after 'to'.")
            return date_from, date_to

        if params.get('fiscal_year'):
            try:
                fy = int(params['fiscal_year'])
            except ValueError:
                raise reports_lib.ReportValidationError("'fiscal_year' must be a whole B.S. year, e.g. 2083.")
            try:
                date_from = bs_calendar.bs_month_start_ad(fy, bs_calendar.SHRAWAN_MONTH)
                end_year, end_month = bs_calendar.bs_add_months(fy, bs_calendar.SHRAWAN_MONTH, 11)
                date_to = bs_calendar.bs_month_end_ad(end_year, end_month)
            except bs_calendar.BSDateOutOfRangeError as exc:
                raise reports_lib.ReportValidationError(str(exc))
            return date_from, date_to

        if params.get('bs_year'):
            try:
                bs_year = int(params['bs_year'])
                bs_month = int(params['bs_month']) if params.get('bs_month') else None
            except ValueError:
                raise reports_lib.ReportValidationError("'bs_year'/'bs_month' must be whole numbers.")
            try:
                if bs_month:
                    date_from = bs_calendar.bs_month_start_ad(bs_year, bs_month)
                    date_to = bs_calendar.bs_month_end_ad(bs_year, bs_month)
                else:
                    date_from = bs_calendar.bs_month_start_ad(bs_year, 1)
                    date_to = bs_calendar.bs_month_end_ad(bs_year, 12)
            except (bs_calendar.BSDateOutOfRangeError, ValueError) as exc:
                raise reports_lib.ReportValidationError(str(exc))
            return date_from, date_to

        try:
            bs_year, bs_month, _ = bs_calendar.ad_to_bs(reports_lib.local_today())
            return bs_calendar.bs_month_start_ad(bs_year, bs_month), reports_lib.local_today()
        except bs_calendar.BSDateOutOfRangeError as exc:
            raise reports_lib.ReportValidationError(str(exc))

    def get(self, request, *args, **kwargs):
        try:
            date_from, date_to = self._resolve_range(request.query_params)
        except reports_lib.ReportValidationError as exc:
            return Response({'status': 'error', 'message': exc.message}, status=400)

        data = pl_report.build_pl(date_from, date_to)

        if request.query_params.get('export') == 'csv':
            rows = [
                {
                    'cost_centre': r['cost_centre'], 'revenue': r['revenue'],
                    'direct_cost': r['direct_cost'], 'allocated_shared_cost': r['allocated_shared_cost'],
                    'depreciation': r['depreciation'], 'profit': r['profit'],
                    'margin_pct': r['margin_pct'] if r['margin_pct'] is not None else '',
                }
                for r in data['farm_cost_centres']
            ]
            return _csv_response(
                rows,
                ['cost_centre', 'revenue', 'direct_cost', 'allocated_shared_cost', 'depreciation', 'profit', 'margin_pct'],
                'profit_and_loss.csv',
            )

        return Response(_decimalize(data))


# ─── Season/batch costing ("By batch" view inside the Profit & Loss tab) ──

BATCH_LIST_CSV_FIELDS = ['code', 'name', 'status', 'total_cost', 'harvested_kg', 'cost_per_kg', 'revenue', 'profit_to_date']
BATCH_DETAIL_CSV_FIELDS = [
    'category', 'amount', 'harvested_kg', 'cost_per_kg', 'sold_kg', 'waste_kg', 'remaining_kg',
    'revenue', 'cost_of_sold', 'waste_loss', 'remaining_value', 'profit_to_date',
]


class ReportBatchListView(APIView):
    """GET /api/v1/reports/batches/ -- the "By batch" list inside the
    Profit & Loss tab. Same owner/manager gate as ReportPLView; not
    date-range-scoped at all (a batch's own lifecycle is what matters,
    same reasoning as ReportTargetView elsewhere in this file)."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsOwnerOrManager]

    def get(self, request, *args, **kwargs):
        rows = batch_report.list_batches()

        if request.query_params.get('export') == 'csv':
            return _csv_response(rows, BATCH_LIST_CSV_FIELDS, 'batches.csv')

        return Response({'batches': _decimalize(rows)})


class ReportBatchDetailView(APIView):
    """GET /api/v1/reports/batches/<code>/ -- the full single-batch
    report (shop/batch_report.py's build_batch_report()). ?export=csv
    exports the cost-by-category breakdown with the headline numbers
    repeated on every row, so a spreadsheet opens to one flat table
    rather than two."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsOwnerOrManager]

    def get(self, request, code, *args, **kwargs):
        try:
            data = batch_report.build_batch_report(code)
        except batch_report.BatchReportError as exc:
            return Response({'status': 'error', 'message': exc.message}, status=exc.status)

        if request.query_params.get('export') == 'csv':
            rows = [
                {
                    'category': cat, 'amount': amt, 'harvested_kg': data['harvested_kg'],
                    'cost_per_kg': data['cost_per_kg'] if data['cost_per_kg'] is not None else '',
                    'sold_kg': data['sold_kg'] if data['sold_kg'] is not None else '',
                    'waste_kg': data['waste_kg'] if data['waste_kg'] is not None else '',
                    'remaining_kg': data['remaining_kg'] if data['remaining_kg'] is not None else '',
                    'revenue': data['revenue'] if data['revenue'] is not None else '',
                    'cost_of_sold': data['cost_of_sold'] if data['cost_of_sold'] is not None else '',
                    'waste_loss': data['waste_loss'] if data['waste_loss'] is not None else '',
                    'remaining_value': data['remaining_value'] if data['remaining_value'] is not None else '',
                    'profit_to_date': data['profit_to_date'] if data['profit_to_date'] is not None else '',
                }
                for cat, amt in (data['cost']['by_category'].items() or [('', data['cost']['total'])])
            ]
            return _csv_response(rows, BATCH_DETAIL_CSV_FIELDS, f'batch_{code}.csv')

        return Response(_decimalize(data))
