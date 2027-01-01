from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse, HttpResponse
from django.utils.html import escape
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.admin.views.decorators import staff_member_required
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.urls import reverse
from django.contrib import messages
from .models import NewsletterSubscriber, ContactMessage, ProductOrder, Review, Wishlist
from .emails import (
    send_order_received_email,
    send_order_cancelled_email,
    send_resend_email,
)

# Home-page category sections (Step 2 of the "home page: category sections
# from the database" task) -- Category has no slug field (checked:
# shop/models.py only gives it name/parent/icon/order), so these are
# matched by the exact stored `name` string instead.
#
# HOME_EXCLUDED_CATEGORIES: top-level categories already covered by the
# hand-written Fruits/Honey/Pickles/Vegetables sections further up
# index.html, so the DB-driven loop below must not duplicate them. The
# real stored names are Nepali, not the English labels used in
# conversation: 'फलफूल' (Fruits), 'मह' (Honey), 'अचार' (Pickles),
# 'तरकारी' (Vegetables).
HOME_EXCLUDED_CATEGORIES = ['फलफूल', 'मह', 'अचार', 'तरकारी']

# Categories to hide from the home page later (e.g. while still being set
# up) without touching the exclusion list above, which is specifically
# "already covered elsewhere on this page". Empty for now.
HOME_HIDDEN_CATEGORIES = []


def home(request):
    from .models import Category, Product
    featured_products = Product.objects.public().filter(
        is_available=True
    ).exclude(main_image='').order_by('?')[:6]

    # One entry per other top-level category that has at least one
    # available product (including products filed under its
    # subcategories) -- Category.Meta.ordering is already ['order',
    # 'name'], so the queryset's own default order is exactly what's
    # asked for (Category.order then name); a category with none shows no
    # section at all (handled by just not appending it here).
    skip_names = set(HOME_EXCLUDED_CATEGORIES) | set(HOME_HIDDEN_CATEGORIES)
    other_category_sections = []
    for category in Category.objects.filter(parent=None).exclude(name__in=skip_names):
        subcategory_ids = category.subcategories.values_list('id', flat=True)
        products = list(
            Product.objects.public()
            .filter(category_id__in=[category.id, *subcategory_ids], is_available=True)
            .exclude(main_image='')
            .select_related('category')
            .prefetch_related('variants')
            .order_by('name')
        )
        if products:
            other_category_sections.append({'category': category, 'products': products})

    return render(request, 'index.html', {
        'featured_products': featured_products,
        'other_category_sections': other_category_sections,
    })

def contact(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        subject = request.POST.get('subject', 'General Inquiry').strip()
        message = request.POST.get('message', '').strip()

        if name and email and message:
            ContactMessage.objects.create(
                name=name,
                email=email,
                phone=phone,
                subject=subject,
                message=message,
            )
            send_resend_email(
                to=settings.ADMIN_EMAIL,
                subject=f'📩 New Message from {name} — Angan Baari',
                body=f'''
New contact message received!

━━━━━━━━━━━━━━━━━━━━━━
📩 MESSAGE DETAILS
━━━━━━━━━━━━━━━━━━━━━━
Name    : {name}
Email   : {email}
Phone   : {phone or 'Not provided'}
Subject : {subject}
Message : {message}
━━━━━━━━━━━━━━━━━━━━━━
                ''',
            )
            send_resend_email(
                to=email,
                subject='✅ Message Received — Angan Baari',
                body=f'''
नमस्ते {name}! 🌿

Thank you for contacting Angan Baari!
We will get back to you within 12-36 hours.

Subject : {subject}
Message : {message}

📱 WhatsApp: https://wa.me/9779821497981

Angan Baari Team 🌱
                ''',
            )
            return JsonResponse({'status': 'success'})
        return JsonResponse({'status': 'error'})
    return redirect('home')

def place_order(request):
    if request.method == 'POST':
        order = ProductOrder.objects.create(
            name=request.POST.get('name'),
            email=request.POST.get('customer-email'),
            phone=request.POST.get('phone', ''),
            address=request.POST.get('delivery-address', ''),
            product_interest=request.POST.get('product', ''),
            message=request.POST.get('message', ''),
        )
        try:
            send_order_received_email(order)
        except Exception:
            pass
        return render(request, 'success.html', {'order': order})
    return redirect('home')

def cancel_order(request, token):
    order = get_object_or_404(ProductOrder, cancel_token=token)

    if order.status == 'cancelled':
        return render(request, 'cancel.html', {
            'order': order,
            'already_cancelled': True
        })

    if not order.can_cancel():
        return render(request, 'cancel.html', {
            'order': order,
            'expired': True
        })

    if request.method == 'POST':
        order.status = 'cancelled'
        order.save()
        ensure_order_cancellation_stock_returned(order)
        send_order_cancelled_email(order)
        return render(request, 'cancel.html', {
            'order': order,
            'cancelled': True
        })

    return render(request, 'cancel.html', {'order': order})


@login_required
def reorder(request, order_id):
    """Re-add a past order's items to the current cart, using a structured
    snapshot saved at checkout time. Orders placed before this field existed
    have no snapshot and can't be reordered. Fixed-weight items (goat/chicken)
    are always skipped since each listing is one unique animal — the exact
    one from a past order is very unlikely to still be available."""
    from .models import Product
    order = get_object_or_404(ProductOrder, id=order_id, email=request.user.email)

    if not order.cart_snapshot:
        messages.error(request, "This order can't be reordered — it was placed before this feature existed.")
        return redirect('profile')

    cart = get_cart(request)
    added_count = 0
    skipped_count = 0

    for line in order.cart_snapshot:
        product_id = line.get('product_id')
        try:
            product = Product.objects.public().get(id=product_id, is_available=True)
        except Product.DoesNotExist:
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
            line_key = make_line_key(product.id, weight_str)
            qty_to_add = 1  # each variable-weight line represents one weight-slice, same as add_to_cart
            weight_for_cart = weight_str
            weight_step_for_cart = str(product.weight_step)
            weight_unit_for_cart = product.weight_unit_label
        else:  # fixed_quantity
            line_key = make_line_key(product.id, None)
            qty_to_add = qty
            weight_for_cart = None
            weight_step_for_cart = None
            weight_unit_for_cart = None

        if line_key in cart and isinstance(cart[line_key], dict):
            cart[line_key]['qty'] = int(cart[line_key].get('qty', 0) or 0) + qty_to_add
        else:
            cart[line_key] = {
                'product_id': product.id,
                'name': product.name,
                'price': str(product.price),
                'price_unit': product.price_unit,
                'image': product.main_image.url if product.main_image else '',
                'slug': product.slug,
                'qty': qty_to_add,
                'weight': weight_for_cart,
                'pricing_mode': product.pricing_mode,
                'weight_step': weight_step_for_cart,
                'weight_unit_label': weight_unit_for_cart,
            }
        added_count += 1

    save_cart(request, cart)

    if added_count and skipped_count:
        messages.success(request, f"Added {added_count} item(s) to your cart. {skipped_count} item(s) from this order are no longer available.")
    elif added_count:
        messages.success(request, f"Added {added_count} item(s) to your cart.")
    else:
        messages.error(request, "None of the items from this order are available to reorder right now.")

    return redirect('cart')


def newsletter_signup(request):
    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        name = request.POST.get('name', '').strip()
        if email:
            subscriber, created = NewsletterSubscriber.objects.get_or_create(email=email)
            if created:
                subscriber.name = name
                subscriber.save()
                send_resend_email(
                    to=email,
                    subject='🌿 Welcome to Angan Baari Newsletter!',
                    body=f'''
नमस्ते {name or 'valued customer'}! 🌿

Thank you for subscribing to Angan Baari newsletter!

You will now receive updates about:
🌱 New seasonal products
🍯 Fresh honey harvests
🥭 Fruit availability
🎉 Special offers and discounts

📱 Order via WhatsApp:
https://wa.me/9779821497981

Angan Baari Team 🌱
                    ''',
                )
        return redirect('/?subscribed=1#newsletter')
    return redirect('home')

def newsletter_unsubscribe(request, token):
    """Shows a confirm/cancel step first — visiting the link alone (e.g. an
    email client pre-fetching links, or a misclick) does NOT unsubscribe
    anyone. Only actually unsubscribes once the person clicks "Yes" and the
    form is submitted via POST."""
    subscriber = get_object_or_404(NewsletterSubscriber, unsubscribe_token=token)

    if request.method == 'POST':
        if subscriber.is_subscribed:
            subscriber.is_subscribed = False
            subscriber.save()

        return HttpResponse(f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Unsubscribed — Angan Baari</title>
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style>
  body {{ font-family: -apple-system, sans-serif; background:#1a2f1e; color:#fff;
          display:flex; align-items:center; justify-content:center; min-height:100vh;
          margin:0; padding:24px; text-align:center; }}
  .card {{ max-width:420px; }}
  h1 {{ font-size:1.5rem; margin-bottom:12px; }}
  p {{ color:rgba(255,255,255,0.7); line-height:1.6; }}
  a {{ color:#c9a84c; }}
</style></head>
<body>
  <div class="card">
    <h1>You've been unsubscribed 🌿</h1>
    <p>{escape(subscriber.email)} will no longer receive newsletter emails from Angan Baari.</p>
    <p>Changed your mind? You can always resubscribe from our <a href="/">website</a>.</p>
  </div>
</body></html>""")

    # GET — show the confirm/cancel step, nothing is changed yet
    from django.middleware.csrf import get_token
    csrf_token = get_token(request)

    return HttpResponse(f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Unsubscribe? — Angan Baari</title>
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style>
  body {{ font-family: -apple-system, sans-serif; background:#1a2f1e; color:#fff;
          display:flex; align-items:center; justify-content:center; min-height:100vh;
          margin:0; padding:24px; text-align:center; }}
  .card {{ max-width:420px; }}
  h1 {{ font-size:1.5rem; margin-bottom:12px; }}
  p {{ color:rgba(255,255,255,0.7); line-height:1.6; margin-bottom:28px; }}
  .btn-row {{ display:flex; gap:12px; justify-content:center; flex-wrap:wrap; }}
  button, a.btn {{ padding:12px 24px; border-radius:50px; border:none; font-size:0.92rem;
          font-weight:700; cursor:pointer; text-decoration:none; display:inline-block;
          font-family:inherit; }}
  .btn-yes {{ background:#c9a84c; color:#1a2f1e; }}
  .btn-yes:hover {{ background:#e8cc84; }}
  .btn-no {{ background:transparent; color:#fff; border:1px solid rgba(255,255,255,0.25) !important; }}
  .btn-no:hover {{ background:rgba(255,255,255,0.08); }}
</style></head>
<body>
  <div class="card">
    <h1>Are you sure? 🌿</h1>
    <p>Do you want to stop receiving newsletter emails from Angan Baari at<br><strong>{escape(subscriber.email)}</strong>?</p>
    <div class="btn-row">
      <form method="post" style="margin:0;">
        <input type="hidden" name="csrfmiddlewaretoken" value="{csrf_token}">
        <button type="submit" class="btn-yes">Yes, unsubscribe</button>
      </form>
      <a href="/" class="btn btn-no">No, keep me subscribed</a>
    </div>
  </div>
</body></html>""")


def error_404(request, exception):
    return render(request, '404.html', status=404)

def error_500(request):
    return render(request, '500.html', status=500)

def product_detail(request, slug):
    from .models import Product
    product = get_object_or_404(Product.objects.public(), slug=slug)
    related_products = Product.objects.public().filter(
        category=product.category
    ).exclude(id=product.id)[:3]
    reviews = product.reviews.filter(is_approved=True)
    review_count = reviews.count()
    avg_rating = round(sum(r.rating for r in reviews) / review_count, 1) if review_count else None

    variants = []
    if product.pricing_mode == 'fixed_weight':
        variants = product.variants.filter(is_available=True).order_by('weight')

    is_wishlisted = False
    if request.user.is_authenticated:
        is_wishlisted = Wishlist.objects.filter(user=request.user, product=product).exists()

    return render(request, 'product_detail.html', {
        'product': product,
        'related_products': related_products,
        'reviews': reviews,
        'review_count': review_count,
        'avg_rating': avg_rating,
        'ratings': Review.RATING_CHOICES,
        'variants': variants,
        'is_wishlisted': is_wishlisted,
    })

def submit_review(request, slug):
    from .models import Product
    product = get_object_or_404(Product.objects.public(), slug=slug)
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        rating = request.POST.get('rating', '').strip()
        comment = request.POST.get('comment', '').strip()
        if name and rating and comment:
            Review.objects.create(
                product=product,
                name=name,
                rating=int(rating),
                comment=comment,
                is_approved=False,  # needs admin approval
            )
            return redirect(product.get_absolute_url() + '?reviewed=1')
    return redirect(product.get_absolute_url())


@login_required
def wishlist_toggle(request, product_id):
    """Add/remove a product from the logged-in user's wishlist. Login is
    required since Wishlist rows are tied to a real user account — there's
    no session-based wishlist for anonymous visitors (unlike the cart)."""
    from .models import Product
    product = get_object_or_404(Product, id=product_id)
    existing = Wishlist.objects.filter(user=request.user, product=product).first()
    if existing:
        existing.delete()
        is_saved = False
    else:
        variant = None
        if product.pricing_mode == 'fixed_weight':
            variant_id = request.POST.get('variant_id')
            if variant_id:
                variant = product.variants.filter(id=variant_id, is_available=True).first()
            if not variant:
                available = sorted(product.available_variants(), key=lambda v: v.total_price())
                variant = available[0] if available else None
        Wishlist.objects.create(user=request.user, product=product, variant=variant)
        is_saved = True

    if is_ajax(request):
        return JsonResponse({'status': 'ok', 'is_saved': is_saved})
    return redirect(request.META.get('HTTP_REFERER', '/shop/'))


@login_required
def wishlist_set_variant(request, product_id):
    """Change which size/animal a fixed-weight wishlist item points to —
    e.g. switching a wishlisted goat from the 15kg listing to the 20kg one."""
    from .models import Product
    product = get_object_or_404(Product, id=product_id)
    wishlist_item = get_object_or_404(Wishlist, user=request.user, product=product)

    variant_id = request.POST.get('variant_id')
    variant = product.variants.filter(id=variant_id, is_available=True).first()
    if not variant:
        return JsonResponse({'status': 'error', 'message': 'That size is no longer available'}, status=400)

    wishlist_item.variant = variant
    wishlist_item.save(update_fields=['variant'])
    return JsonResponse({
        'status': 'ok',
        'weight': f"{variant.weight:.2f}",
        'price': str(variant.total_price()),
    })


@login_required
def wishlist_move_to_cart(request, product_id):
    """Add a wishlist item to the cart, then remove it from the wishlist —
    a saved item is 'claimed' once it's actually in the cart, matching how
    most shopping wishlists behave. For fixed_weight products, uses whichever
    variant was picked (or currently selected in the dropdown)."""
    from .models import Product
    try:
        product = Product.objects.public().get(id=product_id)
    except Product.DoesNotExist:
        # Wishlist entry is left alone -- only the move-to-cart is refused,
        # same reasoning as every other cart-add path: hidden products
        # don't get silently skipped the way a genuinely deleted one would.
        if is_ajax(request):
            return JsonResponse({'status': 'error', 'message': 'This product is not available.'}, status=404)
        return redirect('cart')

    line_key, weight_str, qty_to_add, fixed_total = resolve_cart_line(request, product)
    mode = product.pricing_mode
    price_to_store = str(fixed_total) if fixed_total is not None else str(product.price)

    cart = get_cart(request)
    if line_key in cart:
        if mode != 'fixed_weight':
            cart[line_key]['qty'] = int(cart[line_key].get('qty', 0) or 0) + qty_to_add
    else:
        cart[line_key] = {
            'product_id': product.id,
            'name': product.name,
            'price': price_to_store,
            'price_unit': '(fixed price)' if mode == 'fixed_weight' else product.price_unit,
            'image': product.main_image.url if product.main_image else '',
            'slug': product.slug,
            'qty': 1 if mode == 'fixed_weight' else qty_to_add,
            'weight': weight_str,
            'pricing_mode': mode,
            'weight_step': str(product.weight_step) if mode == 'variable_weight' else None,
            'weight_unit_label': product.weight_unit_label if mode == 'variable_weight' else None,
        }
    save_cart(request, cart)

    Wishlist.objects.filter(user=request.user, product=product).delete()

    if is_ajax(request):
        return JsonResponse({'status': 'ok', 'count': cart_count(request)})
    return redirect('cart')


# ─── CART SYSTEM ───────────────────────────────────────────────

def get_cart(request):
    return request.session.get('cart', {})

def save_cart(request, cart):
    request.session['cart'] = cart
    request.session.modified = True


# ─── PRICING MODE HELPERS ────────────────────────────────────────
# Every product has an explicit pricing_mode set in admin:
#   variable_weight  -> customer picks the weight, snapped to product.weight_step
#                        (e.g. 0.50 for fruit, 0.25 for pickle jars). Price = rate x weight.
#   fixed_quantity   -> plain quantity stepper, no weight at all (banana/dozen, jars).
#   fixed_weight     -> the product's actual weight is fixed by admin (product.fixed_weight,
#                        e.g. 20kg goat). Customer cannot change qty or weight — one click
#                        adds it, price is locked at rate x fixed_weight.

def format_weight(raw, step='0.50'):
    """Snap any incoming weight value to the nearest multiple of `step` and
    return it as a 2-decimal string, e.g. with step=0.50: '1.2' -> '1.00',
    '1.3' -> '1.50'. Falls back to one step on bad/zero/negative input so a
    cart line is never silently dropped."""
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
    try:
        step_dec = Decimal(str(step)) if step else Decimal('0.50')
        if step_dec <= 0:
            step_dec = Decimal('0.50')
    except (InvalidOperation, TypeError, ValueError):
        step_dec = Decimal('0.50')
    try:
        weight = Decimal(str(raw))
        if weight <= 0:
            weight = step_dec
        snapped = (weight / step_dec).to_integral_value(rounding=ROUND_HALF_UP) * step_dec
        if snapped <= 0:
            snapped = step_dec
        return f"{snapped:.2f}"
    except (InvalidOperation, TypeError, ValueError, ZeroDivisionError):
        return f"{step_dec:.2f}"


def resolve_cart_line(request, product):
    """Given the POST data and a product, figure out how this add-to-cart
    should behave based on the product's pricing_mode. Returns
    (line_key, weight_str, qty_to_add, fixed_total_price).
    fixed_total_price is only set (not None) for fixed_weight products —
    it's the locked total for the SPECIFIC animal/variant chosen, already
    computed, so the cart never has to multiply price x weight for these."""
    mode = product.pricing_mode

    if mode == 'variable_weight':
        step = product.weight_step or '0.50'
        weight_str = format_weight(request.POST.get('weight', step), step)
        line_key = make_line_key(product.id, weight_str)
        return line_key, weight_str, 1, None

    if mode == 'fixed_weight':
        variant = None
        variant_id = request.POST.get('variant_id')
        if variant_id:
            variant = product.variants.filter(id=variant_id, is_available=True).first()
        if not variant:
            # No variant chosen (e.g. one-click add from the shop grid) —
            # default to the cheapest available size.
            variant = sorted(product.available_variants(), key=lambda v: v.total_price())[:1]
            variant = variant[0] if variant else None

        if variant:
            weight_str = f"{variant.weight:.2f}"
            fixed_total = variant.total_price()
            line_key = f"{product.id}_v{variant.id}"
        elif product.fixed_weight:
            # Fallback for a fixed_weight product with no variant rows added yet.
            from decimal import Decimal
            weight_str = f"{Decimal(str(product.fixed_weight)):.2f}"
            fixed_total = round(Decimal(str(product.price)) * Decimal(str(product.fixed_weight)), 2)
            line_key = make_line_key(product.id, weight_str)
        else:
            weight_str = None
            fixed_total = product.price
            line_key = make_line_key(product.id, None)
        return line_key, weight_str, 1, fixed_total

    # fixed_quantity (also the safe default for legacy/unset products)
    try:
        qty_to_add = max(1, int(request.POST.get('quantity', 1)))
    except (TypeError, ValueError):
        qty_to_add = 1
    line_key = make_line_key(product.id, None)
    return line_key, None, qty_to_add, None

def make_line_key(product_id, weight_str):
    """Weighted lines get a composite key so the same product at two
    different weights becomes two separate cart lines. Non-weighted
    lines keep the plain product id, unchanged from before."""
    if weight_str:
        return f"{product_id}_{weight_str}"
    return str(product_id)

def parse_line_key(line_key):
    """Returns (product_id_str, weight_str_or_None)."""
    if '_' in line_key:
        pid, weight_str = line_key.split('_', 1)
        return pid, weight_str
    return line_key, None

def extract_variant_id(line_key):
    """For fixed_weight cart lines, line_key looks like '{product_id}_v{variant_id}'
    (see resolve_cart_line above). Returns the variant_id as int, or None for
    every other line shape (variable_weight/fixed_quantity lines never have
    a variant at all)."""
    if '_v' in line_key:
        try:
            return int(line_key.rsplit('_v', 1)[1])
        except (ValueError, IndexError):
            return None
    return None

def create_order_inventory_movements(order, movement_type):
    """Create one InventoryMovement per line in this order's cart_snapshot —
    'sale' when an order is placed, 'return' when one is cancelled."""
    create_inventory_movements_from_snapshot(
        order.cart_snapshot, movement_type, source='website',
        related_order=order, note=f"Order {order.order_number}",
    )


def ensure_order_cancellation_stock_returned(order):
    """Idempotent: returns this order's stock ('return' movements) unless
    it's already been returned, or there was never a 'sale' movement to
    return in the first place (e.g. every line was invalid at checkout).

    Called from THREE places that can each independently set
    status='cancelled' on the same order — the profile-page cancel
    (api.views.OrderCancelView), the emailed cancel-token link
    (cancel_order() below), and a plain status change in Django admin
    (shop/signals.py's return_stock_when_order_cancelled, reacting to
    ANY ProductOrder save with status='cancelled' — previously admin had
    no such reaction at all, so cancelling there silently never returned
    stock). The idempotency check here is what makes it safe for all
    three to call this without ever double-returning the same order's
    stock, regardless of which path (or combination of paths) cancels
    it."""
    from .models import InventoryMovement

    if not InventoryMovement.objects.filter(related_order=order, movement_type='sale').exists():
        return
    if InventoryMovement.objects.filter(related_order=order, movement_type='return').exists():
        return
    create_order_inventory_movements(order, 'return')

def create_inventory_movements_from_snapshot(cart_snapshot, movement_type, source,
                                               related_order=None, related_pos_sale=None, note=None,
                                               strict=False):
    """Shared by website checkout/cancellation and the shop POS — creates one
    InventoryMovement per cart line.

    strict=False (the default, used by the website): never raises. A bad
    line is silently skipped rather than losing a customer's whole order
    over one problem line — matching this file's existing email
    try/except pattern.

    strict=True (used by the POS): re-raises any failure, AND calls
    full_clean() on each movement so the model's own oversell/quantity
    rules are actually enforced — skipped everywhere else in this file,
    since full_clean() isn't called automatically on save(). The caller is
    expected to wrap this in transaction.atomic() so a failure on any line
    rolls back the whole sale rather than leaving a partial one. This is a
    deliberate difference from the website: an in-person sale hasn't been
    promised to anyone yet, so blocking it here (and letting the cashier
    handle it face to face) is more correct than silently allowing an
    oversell the way we accept for an already-placed online order.

    Returns {cart_snapshot index: the InventoryMovement actually created}
    — a genuinely zero-quantity line (skipped, see "if quantity <= 0"
    below) or one that raised under strict=False just has no entry.
    Existing callers that don't use this return value are unaffected.
    """
    from decimal import Decimal
    from .models import Product, InventoryMovement
    created = {}
    if not cart_snapshot:
        return created
    for index, line in enumerate(cart_snapshot):
        try:
            product = Product.objects.get(id=line.get('product_id'))
            qty = int(line.get('qty', 0) or 0)
            weight = line.get('weight')
            variant_id = line.get('variant_id')
            variant = None

            if product.pricing_mode == 'fixed_weight':
                quantity = Decimal('1')  # enforced shape — one animal per movement
                if variant_id:
                    variant = product.variants.filter(id=variant_id).first()
            elif product.pricing_mode == 'variable_weight':
                quantity = Decimal(str(qty)) * Decimal(str(weight or 0))
            else:  # fixed_quantity
                quantity = Decimal(str(qty))
                unit_id = line.get('unit_id')
                if unit_id:
                    unit = product.selling_units.filter(id=unit_id).first()
                    if unit:
                        # e.g. 1 Crate of eggs removes 30 pieces from stock —
                        # inventory is always tracked in the product's own
                        # base counting unit, never in whatever unit was sold.
                        quantity *= Decimal(str(unit.quantity_in_base_units))

            if quantity <= 0:
                continue

            # InventoryMovement.quantity is DecimalField(max_digits=8,
            # decimal_places=3): a larger value (e.g. from a guest order
            # with a huge qty/weight, before the API caps existed) is
            # stored by SQLite but raises decimal.InvalidOperation when
            # read back, permanently breaking every stock read for the
            # product. Never write a quantity the field cannot hold --
            # skip the line on the website path, fail the sale on the
            # strict POS path, same split as every other bad line here.
            if quantity > Decimal('99999.999'):
                if strict:
                    from django.core.exceptions import ValidationError
                    raise ValidationError(
                        f'Quantity {quantity} for {product.name} exceeds the '
                        'maximum recordable stock movement.'
                    )
                continue

            movement = InventoryMovement(
                product=product,
                variant=variant,
                movement_type=movement_type,
                source=source,
                quantity=quantity,
                related_order=related_order,
                related_pos_sale=related_pos_sale,
                note=note,
            )
            if strict:
                movement.full_clean()
            movement.save()
            created[index] = movement
        except Exception:
            if strict:
                raise
            continue
    return created


def create_pos_sale_lines(sale, cart_snapshot, line_totals, movements_by_index, list_line_totals=None):
    """Writes one POSSaleLine per cart line for a just-created POS sale.
    Called from inside create_pos_sale()'s own transaction.atomic() block,
    right after create_inventory_movements_from_snapshot() creates the
    matching InventoryMovement rows for the same cart_snapshot — kept as
    its own small function (per the brief) even though create_pos_sale()
    is currently its only caller: POSSaleView.post() (api/views.py) is a
    thin wrapper around create_pos_sale(), not a second implementation
    (the old pos_create_sale()/the-two-callers situation this was meant to
    guard against was already consolidated in POS-PWA Phase 1 — see
    create_pos_sale()'s own docstring).

    quantity/unit_cost come from the InventoryMovement actually created
    for that cart index, never recomputed separately — a line with no
    matching movement (a genuinely zero-quantity line) gets quantity=0,
    unit_cost=None rather than guessing. list_line_totals is only ever
    non-None for a wholesale sale (see POSSaleLine.list_line_total)."""
    from decimal import Decimal
    from .models import POSSaleLine

    for index, line in enumerate(cart_snapshot):
        movement = movements_by_index.get(index)
        POSSaleLine.objects.create(
            sale=sale,
            product_id=line['product_id'],
            variant_id=line.get('variant_id'),
            quantity=movement.quantity if movement else Decimal('0'),
            line_total=line_totals[index],
            list_line_total=(list_line_totals[index] if list_line_totals else None),
            unit_cost=movement.unit_cost if movement else None,
        )


class POSSaleValidationError(Exception):
    """Raised by create_pos_sale() for any business-rule failure (bad cart
    line, payments not matching the required total, missing customer for a
    credit line, insufficient stock). Callers translate .message/.status
    into their own response shape (JsonResponse for the traditional POS
    view, DRF Response for the API one) rather than each re-implementing
    the same validation.

    `reason` is an optional short machine-readable tag, distinct from the
    human-readable `message`, that lets a caller distinguish WHICH kind of
    400 this is without string-matching the message. Currently only set to
    'offer_unavailable' by resolve_pos_coupon()/resolve_pos_offer_discount()/
    resolve_pos_combo_lines() — this is what lets
    static/js/pos-offline-queue.js give "a discount on this queued sale is
    no longer valid" its own distinct queue state (`offerChanged`) instead
    of lumping it in with every other unrelated 400 under the generic
    `failed` state. None (the default) for every other validation failure,
    which keeps falling into the existing generic-400 handling unchanged."""

    def __init__(self, message, status=400, reason=None):
        self.message = message
        self.status = status
        self.reason = reason
        super().__init__(message)


VAT_RATE = 0.13  # 13% — Nepal's standard VAT rate. A constant, not a
                 # literal, so the one place this ever needs to change is
                 # here, not scattered through every total computation.


def get_pos_operator(request, queued_operator_id=None):
    """Resolves the operator a sale should be attributed to.

    Normally (queued_operator_id=None) this is the currently-unlocked
    operator from session state that PosUnlockView sets on a successful PIN
    match — never from client input (request.data), which would let any
    request just claim to be any staff member without that person actually
    entering their PIN on this terminal/session.

    queued_operator_id is the one deliberate, narrow exception to that: an
    operator id captured client-side (pos.html's currentOperator.id) at the
    exact moment an offline sale was QUEUED, carried in the queued payload's
    queued_operator_id field (POSSaleCreateSerializer), and only ever
    present when POSSaleView.post() is replaying that queued entry — a live
    online sale never sends it. Without this, a queued sale replaying after
    a shift change would be attributed to whoever happens to be PIN-
    unlocked at REPLAY time, not whoever actually rang it up while offline.
    This grants no additional access: every POST here already requires a
    live is_staff Django session regardless of which operator id is used,
    so this only changes who a sale is ATTRIBUTED to, never whether the
    request is authorized. The id is still independently re-validated
    against UserProfile/is_active/is_staff below, same as the normal path —
    an operator deactivated between queuing and replay is rejected the same
    as any other invalid operator.

    Raises POSSaleValidationError(status=403) if there's no operator id to
    resolve (terminal never unlocked / since locked), or the identified
    profile's user is no longer active/staff. Shared by sale creation and
    credit repayment — both callers catch POSSaleValidationError the same
    way regardless of which one raised it.
    """
    from .models import UserProfile

    operator_id = queued_operator_id or request.session.get('pos_operator_id')
    if not operator_id:
        raise POSSaleValidationError('Terminal is locked — enter a PIN first.', status=403)
    try:
        return UserProfile.objects.select_related('user').get(
            user_id=operator_id, user__is_staff=True, user__is_active=True,
        ).user
    except UserProfile.DoesNotExist:
        raise POSSaleValidationError('Terminal is locked — enter a PIN first.', status=403)


def resolve_pos_coupon(code, subtotal):
    """Validate a coupon code against a cart subtotal — same rules as the
    website checkout's coupon handling (Coupon.is_live(), min_order_amount,
    Coupon.calculate_discount()), factored out here so both the live
    /pos/coupon/validate/ preview and create_pos_sale()'s own server-side
    recheck use exactly one implementation.

    `subtotal` must already exclude any offer/combo-discounted lines (see
    the coupon_eligible_subtotal callers compute in create_pos_sale() and
    pos.html's couponEligibleSubtotal()) — a coupon never discounts a line
    that's already discounted by an Offer, so this function never sees
    those lines' value at all, not even to apply min_order_amount against.

    Returns (coupon_obj_or_None, discount_amount, error_message_or_None).
    A blank/whitespace code returns (None, Decimal('0'), None) — "no coupon"
    is not an error. discount_amount is always quantized to 2dp so it lines
    up exactly with the 2dp totals the rest of the sale math uses.
    """
    from decimal import Decimal, ROUND_HALF_UP
    from .models import Coupon

    code = (code or '').strip().upper()
    if not code:
        return None, Decimal('0'), None

    try:
        coupon_obj = Coupon.objects.get(code=code)
    except Coupon.DoesNotExist:
        return None, Decimal('0'), 'Invalid coupon code.'

    if not coupon_obj.is_live():
        return None, Decimal('0'), 'This coupon has expired or is no longer active.'

    subtotal = Decimal(str(subtotal))
    if subtotal < coupon_obj.min_order_amount:
        return None, Decimal('0'), f'Minimum order of Rs. {coupon_obj.min_order_amount:.0f} required for this coupon.'

    discount_amount = coupon_obj.calculate_discount(subtotal).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return coupon_obj, discount_amount, None


def resolve_pos_offer_discount(offer_id, product, base_price):
    """Re-validates a single-product (percent/fixed) Offer server-side and
    returns the discounted price for one unit of `base_price` — never trusts
    a client-sent discounted price, same principle as resolve_pos_coupon().

    `base_price` is whatever this cart line's own per-unit price would
    normally be (product.price, a ProductSellingUnit's price, or a
    fixed_weight variant's total_price) — Offer.discounted_price() just does
    percent/fixed arithmetic on whatever Decimal it's given, so this works
    the same way regardless of pricing_mode.

    Raises POSSaleValidationError if the offer doesn't exist, isn't live,
    is a combo (those go through resolve_pos_combo_lines() instead), or
    doesn't actually include this product.
    """
    from .models import Offer

    try:
        offer = Offer.objects.get(id=offer_id)
    except (Offer.DoesNotExist, ValueError, TypeError):
        raise POSSaleValidationError('That offer no longer exists.', reason='offer_unavailable')
    if offer.discount_type == 'combo':
        raise POSSaleValidationError(f'"{offer.title}" is a combo deal, not a per-product discount.')
    if not offer.is_live():
        raise POSSaleValidationError(f'"{offer.title}" is no longer available.', reason='offer_unavailable')
    if product not in offer.get_products():
        raise POSSaleValidationError(f'{product.name} is not part of "{offer.title}".', reason='offer_unavailable')
    return offer.discounted_price(base_price)


def price_pos_cart_line(*, product, qty, weight, variant_id, unit_id, is_wholesale,
                         price_override, is_single_offer_line, offer_id):
    """The per-pricing_mode line-total computation for one POS cart line —
    extracted out of create_pos_sale()'s own loop so there is exactly ONE
    place this logic lives (create_pos_sale() is still its only caller;
    POSSaleView.post(), api/views.py, was checked and found to already
    delegate entirely to create_pos_sale() with no separate copy of its
    own — this extraction exists so any future second caller, and the
    whole-rupee rounding rule below, only ever have to be right in one
    place). Returns (line_total, list_line_total, unit) — `unit` is only
    ever set for a fixed_quantity line sold by a non-default selling unit,
    and is handed back (rather than re-derived by the caller) purely so
    cart_snapshot can record its id/display name. A combo-priced line's
    `line_total` returned here is NOT final — the caller still overwrites
    it with the combo's own fixed share afterward, same as before this was
    extracted.

    Money rule (new): a variable_weight line's amount — unit price times
    weight, after any single-product offer discount, BEFORE any combo
    override — is rounded to the nearest whole rupee (ROUND_HALF_UP,
    e.g. 17.50->18, 12.49->12), so a cart made only of ordinary lines never
    needs the order-level round-off step in create_pos_sale() to fix up a
    fractional total. Applied regardless of is_wholesale — a manually
    priced wholesale weight line is just as much a cash transaction as a
    retail one, and nobody is handed paisa change either way. fixed_weight
    and fixed_quantity lines are untouched: an animal's price and a
    per-unit catalogue/selling-unit price are already whole-rupee amounts
    in practice, and qty is always an integer, so there is nothing to round
    there.
    """
    from decimal import Decimal, ROUND_HALF_UP

    unit = None
    list_line_total = None
    if product.pricing_mode == 'fixed_weight':
        variant = product.variants.filter(id=variant_id, is_available=True).first() if variant_id else None
        if not variant:
            raise POSSaleValidationError(f'{product.name}: that animal is no longer available.')
        list_line_total = variant.total_price()
        if is_wholesale:
            line_total = price_override if price_override is not None else list_line_total
        else:
            line_total = list_line_total
            if is_single_offer_line:
                line_total = resolve_pos_offer_discount(offer_id, product, line_total)
    elif product.pricing_mode == 'variable_weight':
        catalogue_unit_price = Decimal(str(product.price))
        list_line_total = catalogue_unit_price * Decimal(str(weight or 0))
        if is_wholesale:
            effective_unit_price = price_override if price_override is not None else catalogue_unit_price
            line_total = effective_unit_price * Decimal(str(weight or 0))
        else:
            unit_price = catalogue_unit_price
            if is_single_offer_line:
                unit_price = resolve_pos_offer_discount(offer_id, product, unit_price)
            line_total = unit_price * Decimal(str(weight or 0))
        line_total = line_total.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    else:
        if unit_id:
            unit = product.selling_units.filter(id=unit_id, is_available=True).first()
            if not unit:
                raise POSSaleValidationError(f'{product.name}: that selling unit is no longer available.')
            catalogue_unit_price = unit.price
        else:
            catalogue_unit_price = Decimal(str(product.price))
        list_line_total = catalogue_unit_price * qty
        if is_wholesale:
            effective_unit_price = price_override if price_override is not None else catalogue_unit_price
            line_total = effective_unit_price * qty
        else:
            unit_price = catalogue_unit_price
            if is_single_offer_line:
                unit_price = resolve_pos_offer_discount(offer_id, product, unit_price)
            line_total = unit_price * qty

    return line_total, list_line_total, unit


def resolve_automatic_offer(product):
    """Automatic offer selection for the public website/API surface —
    there is no "which of several applicable offers wins" rule in the POS
    to reuse here: resolve_pos_offer_discount() takes an operator-chosen
    `offer_id`, it never picks among candidates itself. This is a new,
    separate rule for contexts with no human picking one: among every
    currently-live, non-combo Offer whose get_products() includes this
    product, returns whichever gives the LOWEST discounted price on
    `product.price` (ties broken by Offer's own default ordering,
    newest-created first) — the best deal automatically, same spirit as
    "offers are automatic" rather than requiring a chosen offer_id.

    Returns (offer, discounted_price) for the winning offer, or
    (None, None) if no live offer covers this product at all. The
    returned discounted_price is only used to pick a winner; the actual
    line price is still computed by price_pos_cart_line() with that
    offer's id, so weight/qty/variant-specific pricing stays exact --
    including for a selling-unit (ProductSellingUnit) line, where that
    real price is the unit's own price, not `product.price` at all (same
    as the POS: resolve_pos_offer_discount() discounts whatever price
    it's given, independent of `product.price`). This function doesn't
    gate eligibility on `product.price` being set for that same reason —
    a product priced *only* through its selling units (or a fixed_weight
    product with no flat price, pricing coming entirely from
    ProductVariant rows) must still be able to win an offer here; only
    the *ranking* below falls back to treating a blank/zero
    `product.price` as 0 for comparison purposes, never as a reason to
    skip offers for that product altogether."""
    from decimal import Decimal
    from .models import Offer
    from django.utils import timezone

    now = timezone.now()
    best_offer, best_price = None, None
    for offer in Offer.objects.filter(
        is_active=True, start_date__lte=now, end_date__gte=now,
    ).exclude(discount_type='combo'):
        if product not in offer.get_products():
            continue
        candidate_price = offer.discounted_price(product.price)
        if best_price is None or candidate_price < best_price:
            best_offer, best_price = offer, candidate_price
    return best_offer, best_price


def quote_cart_line(*, product, qty, weight, variant_id, unit_id, user_is_authenticated):
    """Public (non-POS, non-wholesale) pricing for one cart line — used by
    CartQuoteView and OrderCreateView (api/views.py). Reuses
    price_pos_cart_line() for the actual line math so the rupee rounding
    exactly matches the POS, including for a `unit_id` (ProductSellingUnit)
    line — price_pos_cart_line() already prices one by the unit's own
    independent price (never base price x factor) and applies an offer
    discount to THAT price, exactly the same way the POS does; nothing
    extra was needed here to get that behaviour.

    Offer pricing is only ever applied when `user_is_authenticated` is
    True (the owner's "offer prices apply only to authenticated
    customers" rule) — a guest always gets `normal_price` as
    `final_price`, but `offer_available` is still reported so the caller
    can tell a guest "log in to get this price" without exposing it.

    Raises POSSaleValidationError (never swallowed here, unlike the
    narrower try/except around the offer-specific repricing below) for
    anything that makes the line un-priceable at all: an invalid/
    unavailable variant or selling unit (price_pos_cart_line()'s own
    checks), or — website/API-only, deliberately NOT added to
    price_pos_cart_line() itself so POS is completely unaffected, since
    its own weight control only ever produces step-aligned values
    client-side and has never needed this check — a variable_weight line
    whose weight is below one weight_step or isn't a whole multiple of
    it. Callers (CartQuoteView, OrderCreateView) catch this and report it
    as this specific line's error rather than failing the whole request.

    Returns a dict (normal_price, final_price, discount, offer_id,
    offer_title, offer_available — all Decimal except the ids/title/bool)
    on success."""
    if product.pricing_mode == 'variable_weight':
        from decimal import Decimal, InvalidOperation
        try:
            weight_decimal = Decimal(str(weight))
        except (InvalidOperation, TypeError, ValueError):
            raise POSSaleValidationError(f'{product.name}: a valid weight is required.')
        step = Decimal(str(product.weight_step or '0.50'))
        unit_label = product.weight_unit_label or 'kg'
        if weight_decimal < step:
            raise POSSaleValidationError(f'{product.name}: weight must be at least {step}{unit_label}.')
        if weight_decimal % step != 0:
            raise POSSaleValidationError(f'{product.name}: weight must be a multiple of {step}{unit_label}.')

    normal_price, _, unit = price_pos_cart_line(
        product=product, qty=qty, weight=weight, variant_id=variant_id, unit_id=unit_id,
        is_wholesale=False, price_override=None, is_single_offer_line=False, offer_id=None,
    )

    offer, _ = resolve_automatic_offer(product)
    final_price = normal_price
    offer_applied = None
    if offer is not None and user_is_authenticated:
        try:
            final_price, _, _ = price_pos_cart_line(
                product=product, qty=qty, weight=weight, variant_id=variant_id, unit_id=unit_id,
                is_wholesale=False, price_override=None, is_single_offer_line=True, offer_id=offer.id,
            )
            offer_applied = offer
        except POSSaleValidationError:
            final_price, offer_applied = normal_price, None

    return {
        'normal_price': normal_price,
        'final_price': final_price,
        'discount': normal_price - final_price,
        'offer_id': offer_applied.id if offer_applied else None,
        'offer_title': offer_applied.title if offer_applied else None,
        'offer_available': offer is not None,
        # Handed back rather than re-derived by the caller -- same reason
        # price_pos_cart_line() itself returns it (see that function's own
        # docstring): so cart_snapshot/the quote response can record the
        # selling unit's id/display name without a second query.
        'selling_unit_id': unit.id if unit else None,
        'selling_unit_name': unit.get_name_display() if unit else None,
    }


def resolve_combo_reference_price(bundle_item, available_variants):
    """For a fixed_weight BundleItem, the price a chosen animal is compared
    against to work out the combo upcharge (see BundleItem.reference_weight).

    Looks for the variant matching reference_weight among `available_variants`
    (today's actually-available animals for this product) and uses its price.
    If none currently matches that exact weight -- animals come and go, the
    one originally priced at the reference weight may be long sold -- falls
    back to the cheapest currently-available variant's price instead of
    erroring out. Returns None if there are no available variants at all
    (caller's problem: nothing can be priced or sold either way).
    """
    if not available_variants:
        return None
    if bundle_item.reference_weight is not None:
        match = next((v for v in available_variants if v.weight == bundle_item.reference_weight), None)
        if match is not None:
            return match.total_price()
    return min(v.total_price() for v in available_variants)


def resolve_pos_combo_lines(cart):
    """Validates every combo-offer group in a cart and returns the
    authoritative, server-computed price for each of their lines — a
    client-sent combo line price is never trusted, same principle as
    resolve_pos_coupon()/resolve_pos_offer_discount().

    A combo "instance" is a set of cart lines sharing the same
    combo_instance_id (a UUID the POS screen generates client-side when the
    cashier taps a combo in the offers picker — one per Offer.bundle_items
    row, exactly like how one real animal/weight/unit becomes one ordinary
    cart line everywhere else in this file). This function:
      1. Groups lines by combo_instance_id.
      2. Re-fetches the combo Offer fresh and confirms it's still live.
      3. Confirms the submitted lines are exactly the offer's current
         BundleItem set (by product_id) — not stale, not tampered with.
      4. Prices each line as its proportional share of combo_price, using
         each BundleItem's *declared* quantity x product.price (not
         whichever specific fixed_weight variant the cashier happened to
         pick) as the apportionment weight — so the money math stays
         deterministic regardless of which particular animal was in stock
         that day. The last line in each group absorbs the rounding
         remainder so the group's lines sum to combo_price exactly.
      5. For a fixed_weight slot (goat/chicken), adds an upcharge on top of
         that share when the cashier picked a heavier/pricier animal than
         BundleItem.reference_weight assumes — see
         resolve_combo_reference_price(). Never a discount: picking at or
         below the reference weight costs exactly the plain share, picking
         above it adds the real price difference. This upcharge is a pure
         add-on, computed after and independent of the remainder-absorption
         above, so the group's *plain* shares still sum to combo_price
         exactly regardless of which line(s) carry an upcharge.

    Returns {cart_index: Decimal(authoritative_price), ...} covering every
    line that belongs to a combo. Raises POSSaleValidationError if any
    combo group is incomplete, stale, or no longer live. Stock deduction
    for these lines is untouched — each one is still a completely ordinary
    product/variant/unit line as far as create_inventory_movements_from_
    snapshot() is concerned; only the price is special-cased here.
    """
    from decimal import Decimal, ROUND_HALF_UP
    from .models import Offer

    groups = {}
    for index, line in enumerate(cart):
        combo_instance_id = line.get('combo_instance_id')
        if combo_instance_id:
            groups.setdefault(combo_instance_id, []).append((index, line))

    line_prices = {}
    for combo_instance_id, entries in groups.items():
        offer_id = entries[0][1].get('offer_id')
        try:
            offer = Offer.objects.get(id=offer_id, discount_type='combo')
        except (Offer.DoesNotExist, ValueError, TypeError):
            raise POSSaleValidationError('One of the combo offers in this cart no longer exists.', reason='offer_unavailable')
        if not offer.is_live():
            raise POSSaleValidationError(f'"{offer.title}" is no longer available.', reason='offer_unavailable')

        bundle_items = list(offer.bundle_items.select_related('product').all())
        natural_total = offer.get_bundle_natural_total()
        if not bundle_items or natural_total <= 0:
            raise POSSaleValidationError(f'"{offer.title}" is not configured correctly.')
        if len(entries) != len(bundle_items):
            raise POSSaleValidationError(
                f'"{offer.title}" in the cart doesn\'t match the current bundle contents — remove and re-add it.',
                reason='offer_unavailable',
            )

        # Match each cart line to exactly one BundleItem by product, consuming
        # each BundleItem at most once (handles a product appearing twice in
        # one bundle) rather than assuming cart order matches bundle order.
        remaining = list(bundle_items)
        allocations = []
        for index, line in entries:
            match = next((bi for bi in remaining if bi.product_id == line.get('product_id')), None)
            if not match:
                raise POSSaleValidationError(
                    f'"{offer.title}" in the cart doesn\'t match the current bundle contents — remove and re-add it.',
                    reason='offer_unavailable',
                )
            remaining.remove(match)
            allocations.append((index, match))

        combo_price = offer.combo_price or natural_total
        running_total = Decimal('0')
        for position, (index, bundle_item) in enumerate(allocations):
            # running_total only ever tracks these plain proportional shares
            # (pre-upcharge) -- a fixed_weight upcharge below is layered on
            # top afterward, never folded into the remainder math, so the
            # last line's share still correctly sums the GROUP to combo_price
            # regardless of which line(s) carry an upcharge.
            if position == len(allocations) - 1:
                price = combo_price - running_total  # last line absorbs the rounding remainder
            else:
                share = (bundle_item.line_total() / natural_total) * combo_price
                price = share.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                running_total += price

            if bundle_item.product.pricing_mode == 'fixed_weight':
                line = cart[index]
                variant_id = line.get('variant_id')
                variant = (
                    bundle_item.product.variants.filter(id=variant_id, is_available=True).first()
                    if variant_id else None
                )
                if not variant:
                    raise POSSaleValidationError(f'{bundle_item.product.name}: that animal is no longer available.')
                available = list(bundle_item.product.available_variants())
                reference_price = resolve_combo_reference_price(bundle_item, available)
                if reference_price is None:
                    raise POSSaleValidationError(
                        f'{bundle_item.product.name}: no animals currently available for this combo.'
                    )
                upcharge = variant.total_price() - reference_price
                if upcharge > 0:
                    price += upcharge

            line_prices[index] = price

    return line_prices


def create_pos_sale(*, client_sale_id, cart, payments, operator_user, customer=None,
                     source='pos', note_prefix='POS sale', coupon_code=None,
                     is_wholesale=False, wholesale_authorized=False, cash_tendered=None):
    """Called by POSSaleView.post() (api/views.py) — the sole entry point
    for completing a POS sale since templates/pos.html's completeSaleBtn
    switched to POST /api/v1/sales/ (POS-PWA Phase 1); the earlier plain-
    Django-view wrapper (pos_create_sale, at /pos/sale/) was removed once
    nothing called it anymore. Computes the cart total (and, once
    BusinessSettings.is_vat_enabled is switched on, the taxable/exempt/VAT
    split), validates the payment lines against it, and — all inside one
    atomic transaction — creates the POSSale, one POSSalePayment per
    payment line, a CreditTransaction for any credit line, and the same
    InventoryMovement rows website checkout writes.

    cashier is set from operator_user, not necessarily whoever's session
    is logged into the terminal — same reasoning as the PIN-unlock work:
    the terminal login can stay active all day while different staff take
    turns operating the register, and operator_user is whoever the PIN
    identified as actually running this specific sale.

    Idempotent on client_sale_id: if a sale with this id already exists,
    it's returned immediately with no re-validation and nothing new
    created — same behavior this already had before payments/VAT existed.

    coupon_code (POS Phase C) is resolved fresh here via resolve_pos_coupon(),
    never trusted from a client-supplied discount_amount — same reasoning
    as the rest of this function's server-side recomputation. See
    resolve_pos_coupon() for the coupon rules themselves and
    pos_validate_coupon() for the pre-checkout preview that uses the same
    function.

    Offers (POS Phase D) live on individual cart lines, not as a function
    parameter, since (unlike one coupon per sale) a cart can mix several
    offer-discounted lines and several combo instances at once:
      - A line with offer_id but no combo_instance_id is a single discounted
        product — resolve_pos_offer_discount() re-derives its price.
      - A group of lines sharing a combo_instance_id is one combo instance —
        resolve_pos_combo_lines() validates the whole group against the
        offer's current BundleItem set and prices every line in it. Stock
        validation/deduction is unaffected either way; offers only ever
        override price.

    Returns (sale, created) — created is False on the idempotent-replay
    path, so callers that distinguish 200 vs 201 (the API path) still can.

    is_wholesale (bulk sale to a named buyer, manual per-line prices, no
    coupons/offers/combos) is authorized by wholesale_authorized, which the
    CALLER computes from request.user (_is_owner_or_manager()) -- this
    function has no request object of its own, but still owns the actual
    enforcement (defaults to False, i.e. fails closed) so it can never be
    bypassed by a caller that forgets to pass it. A non-owner/manager
    sending is_wholesale=True gets a 403 before any pricing happens, so a
    price_override can never produce a discount for them. See CLAUDE.md.

    cash_tendered (optional) is the amount actually handed over in cash --
    only accepted when the payments above include a cash line, and must
    be at least that line's amount (the sale's cash portion, which
    payments_sum's exact-match rule already pins to the real total minus
    every other payment line). change_given is always DERIVED here from
    cash_tendered minus the cash portion; there is no client-sent change
    value at all, so there's nothing to ignore -- the door is closed by
    never accepting one in the first place.
    """
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
    from django.core.exceptions import ValidationError
    from django.db import transaction
    from .models import BusinessSettings, CreditTransaction, POSSale, POSSalePayment, Product

    existing = POSSale.objects.filter(client_sale_id=client_sale_id).first()
    if existing:
        return existing, False

    if not cart:
        raise POSSaleValidationError('Cart is empty.')
    if not payments:
        raise POSSaleValidationError('At least one payment line is required.')

    valid_methods = dict(POSSalePayment.METHOD_CHOICES)
    for line in payments:
        if line.get('method') not in valid_methods:
            raise POSSaleValidationError('Choose a valid payment method for every payment line.')
        try:
            if Decimal(str(line.get('amount'))) <= 0:
                raise POSSaleValidationError('Each payment amount must be greater than zero.')
        except (InvalidOperation, TypeError, ValueError):
            raise POSSaleValidationError('Each payment amount must be a valid number.')

    has_credit_line = any(line['method'] == 'credit' for line in payments)
    if has_credit_line and not customer:
        raise POSSaleValidationError('A customer is required for a credit payment.')

    is_wholesale = bool(is_wholesale)
    if is_wholesale:
        if not wholesale_authorized:
            # A distinct reason tag, not just status=403 -- pos.html's
            # completeSaleBtn handler already treats EVERY plain 403 as
            # "idle-locked mid-checkout, show the PIN screen again"
            # (get_pos_operator() raises that exact same shape for "no PIN
            # unlock yet"), so this needs its own signal to show the real
            # rejection message instead of being swallowed into that.
            raise POSSaleValidationError(
                'Wholesale sales require an owner/manager account.', status=403,
                reason='wholesale_unauthorized',
            )
        if not customer:
            raise POSSaleValidationError('A buyer is required for a wholesale sale.')

    settings_row = BusinessSettings.get_solo()

    # POS Phase D: offers. A combo group's lines are priced entirely by
    # resolve_pos_combo_lines() below (apportioned shares of combo_price);
    # a single-product offer line just gets its usual per-pricing-mode price
    # discounted via resolve_pos_offer_discount(). Either way, stock
    # validation/deduction for every line stays completely ordinary — offers
    # only ever override the money, never the product/variant/unit logic.
    # Skipped entirely for wholesale (not just left unapplied) -- it
    # validates every combo group against the offer's live BundleItem set
    # and RAISES if stale, which must never block an otherwise-fine
    # wholesale sale that happens to carry a leftover combo_instance_id.
    combo_line_prices = {} if is_wholesale else resolve_pos_combo_lines(cart)

    total = Decimal('0')
    # Separate from `total` -- a coupon only ever discounts lines that
    # AREN'T already offer/combo-discounted (see resolve_pos_coupon() call
    # below), so this only accumulates plain, undiscounted lines. Every
    # wholesale line is excluded too (no coupons on a wholesale sale) --
    # this alone is enough to make coupon_eligible_subtotal <= 0 always
    # true for a wholesale sale, which routes it through the existing
    # "nothing eligible" branch below: a coupon code sent anyway is simply
    # ignored, discount_amount stays 0, nothing is rejected.
    coupon_eligible_subtotal = Decimal('0')
    taxable_value = Decimal('0')
    exempt_value = Decimal('0')
    cart_snapshot = []
    # Index-aligned with cart_snapshot -- each line's gross amount BEFORE
    # the sale-level coupon discount below, captured here (not re-derived
    # later) for POSSaleLine.line_total.
    line_totals = []
    # Same index alignment, only ever populated for a wholesale sale (see
    # POSSaleLine.list_line_total's own docstring) -- the catalogue price
    # this line would have cost, captured BEFORE any price_override.
    list_line_totals = []
    try:
        for index, line in enumerate(cart):
            product = Product.objects.get(id=line.get('product_id'), is_available=True)
            qty = int(line.get('qty', 1) or 1)
            weight = line.get('weight')
            variant_id = line.get('variant_id')
            unit_id = line.get('unit_id')
            offer_id = line.get('offer_id')
            combo_instance_id = line.get('combo_instance_id')
            # A combo line's price is fixed by resolve_pos_combo_lines() --
            # offer_id is still recorded on it (set alongside combo_instance_id
            # by the POS screen) but never re-applied as a separate discount.
            # Both are forced off for a wholesale line regardless of what's
            # sent -- "no automatic offers/combos apply" to a wholesale sale.
            is_single_offer_line = bool(offer_id) and not combo_instance_id and not is_wholesale

            price_override = None
            if is_wholesale and line.get('price_override') is not None:
                try:
                    price_override = Decimal(str(line['price_override']))
                except (InvalidOperation, TypeError, ValueError):
                    raise POSSaleValidationError(f'{product.name}: invalid price override.')
                if price_override < 0:
                    raise POSSaleValidationError(f'{product.name}: price override cannot be negative.')

            line_total, list_line_total, unit = price_pos_cart_line(
                product=product, qty=qty, weight=weight, variant_id=variant_id, unit_id=unit_id,
                is_wholesale=is_wholesale, price_override=price_override,
                is_single_offer_line=is_single_offer_line, offer_id=offer_id,
            )

            if combo_instance_id and not is_wholesale:
                line_total = combo_line_prices[index]

            total += line_total
            if not is_wholesale and not offer_id and not combo_instance_id:
                coupon_eligible_subtotal += line_total
            if settings_row.is_vat_enabled and product.is_taxable:
                taxable_value += line_total
            else:
                exempt_value += line_total

            cart_snapshot.append({
                'product_id': product.id, 'weight': weight, 'qty': qty, 'variant_id': variant_id,
                'unit_id': unit.id if unit else None,
                'unit_name': unit.get_name_display() if unit else None,
                'offer_id': offer_id, 'combo_instance_id': combo_instance_id,
            })
            line_totals.append(line_total)
            list_line_totals.append(list_line_total if is_wholesale else None)
    except (Product.DoesNotExist, InvalidOperation, TypeError, ValueError):
        raise POSSaleValidationError('One of the items in this cart is no longer valid.')

    # POS Phase C: coupon discount. Resolved against the pre-tax subtotal of
    # only the non-offer, non-combo lines (coupon_eligible_subtotal) -- a
    # coupon never discounts a line that's already offer/combo-discounted,
    # same reasoning as a combo's fixed bundle price never being touched
    # by anything else. An invalid/expired/no-longer-qualifying code is a
    # hard error here (unlike checkout(), which just shows an error banner
    # and proceeds at full price): the POS operator already told the
    # customer a discount applies, so silently dropping it would complete a
    # sale for more than what was rung up on the screen. The one exception
    # is a cart with nothing left for the coupon to discount at all (every
    # line is offer/combo priced) -- that's not an invalid code, there's
    # just nothing eligible, so the sale completes at full (undiscounted)
    # price instead of being blocked. In the normal UI flow this can't
    # actually happen (pos.html's Apply button already refuses to apply a
    # coupon to an all-offer cart with its own clear toast, the same
    # restricted-subtotal rule mirrored client-side), so reaching this
    # branch server-side means a stale or direct API request, not a
    # cashier action to explain.
    if coupon_code and coupon_code.strip() and coupon_eligible_subtotal <= 0:
        coupon_obj, discount_amount, coupon_error = None, Decimal('0'), None
    else:
        coupon_obj, discount_amount, coupon_error = resolve_pos_coupon(coupon_code, coupon_eligible_subtotal)
    if coupon_error:
        raise POSSaleValidationError(coupon_error, reason='offer_unavailable')
    discounted_subtotal = total - discount_amount

    if settings_row.is_vat_enabled:
        # Spread the discount across taxable/exempt in the same proportion
        # the undiscounted cart had, then compute VAT on the now-smaller
        # taxable amount — a coupon reduces the tax bill too, not just the
        # sticker price.
        ratio = (taxable_value / total) if total > 0 else Decimal('0')
        taxable_value = (discounted_subtotal * ratio).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        exempt_value = discounted_subtotal - taxable_value
        vat_amount = (taxable_value * Decimal(str(VAT_RATE))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        required_total = exempt_value + taxable_value + vat_amount
    else:
        # Dormant scaffolding: regardless of any product's is_taxable flag,
        # nothing is taxable while VAT itself is off.
        taxable_value = Decimal('0')
        vat_amount = Decimal('0')
        exempt_value = discounted_subtotal
        required_total = discounted_subtotal

    # Standard retail cash rounding: nobody pays paisa, so the grand total
    # itself is rounded to the nearest rupee (round-half-up, not Python's
    # bare round() which does banker's rounding and would round e.g. 222.50
    # down to 222 instead of up to 223). taxable_value/exempt_value/
    # vat_amount above are left exactly as computed -- only required_total
    # (what payments must actually match) and the stored round_off_amount
    # change, so the detailed tax breakdown still adds up precisely on its
    # own and the rounding difference lives in exactly one place.
    rounded_total = required_total.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    round_off_amount = (rounded_total - required_total).quantize(Decimal('0.01'))
    required_total = rounded_total

    payments_sum = sum((Decimal(str(line['amount'])) for line in payments), Decimal('0'))
    if payments_sum != required_total:
        raise POSSaleValidationError(
            f'Payments (Rs. {payments_sum}) do not match the sale total (Rs. {required_total}).'
        )

    # Cash received/change given -- cash_tendered is the amount actually
    # handed over (may exceed the sale's own cash portion below, which is
    # what payments_sum above already enforces); change_given is always
    # DERIVED here, from the server's own cash portion, never from any
    # client-sent change value (there isn't one -- the client never sends
    # change, only cash_tendered, exactly to close that door).
    cash_portion = sum(
        (Decimal(str(line['amount'])) for line in payments if line['method'] == 'cash'), Decimal('0')
    )
    change_given = None
    if cash_tendered is not None:
        try:
            cash_tendered = Decimal(str(cash_tendered))
        except (InvalidOperation, TypeError, ValueError):
            raise POSSaleValidationError('Cash received must be a valid number.')
        if cash_portion <= 0:
            raise POSSaleValidationError('Cash received was sent, but this sale has no cash payment line.')
        if cash_tendered < cash_portion:
            raise POSSaleValidationError(
                f'Cash received (Rs. {cash_tendered}) is less than the cash amount (Rs. {cash_portion}).'
            )
        change_given = cash_tendered - cash_portion

    payment_method = payments[0]['method'] if len(payments) == 1 else 'split'

    try:
        with transaction.atomic():
            sale = POSSale.objects.create(
                client_sale_id=client_sale_id,
                cashier=operator_user,
                customer=customer,
                payment_method=payment_method,
                cart_snapshot=cart_snapshot,
                total_amount=required_total,
                taxable_value=taxable_value,
                exempt_value=exempt_value,
                vat_amount=vat_amount,
                coupon=coupon_obj,
                discount_amount=discount_amount,
                round_off_amount=round_off_amount,
                is_wholesale=is_wholesale,
                cash_tendered=cash_tendered,
                change_given=change_given,
            )
            if coupon_obj:
                coupon_obj.used_count += 1
                coupon_obj.save(update_fields=['used_count'])
            for line in payments:
                POSSalePayment.objects.create(
                    sale=sale, method=line['method'], amount=Decimal(str(line['amount'])),
                )
                if line['method'] == 'credit':
                    CreditTransaction.objects.create(
                        customer=customer,
                        amount=Decimal(str(line['amount'])),
                        transaction_type='credit_sale',
                        related_pos_sale=sale,
                        recorded_by=operator_user,
                    )
            movements_by_index = create_inventory_movements_from_snapshot(
                cart_snapshot, 'sale', source=source,
                related_pos_sale=sale, note=f"{note_prefix} {sale.sale_number}",
                strict=True,
            )
            create_pos_sale_lines(sale, cart_snapshot, line_totals, movements_by_index, list_line_totals)
    except ValidationError as e:
        message = '; '.join(e.messages) if hasattr(e, 'messages') else str(e)
        raise POSSaleValidationError(f'Not enough stock: {message}', status=409)
    except POSSaleValidationError:
        raise
    except Exception:
        raise POSSaleValidationError(
            'Could not complete this sale — nothing was charged or recorded. Please try again.'
        )

    return sale, True


def format_money_display(amount):
    """Rs display formatting matching templates/pos.html's own JS
    formatMoney() exactly -- whole rupees show no decimals ("850"), a
    non-zero fraction always shows exactly 2dp ("850.50"), never rounded
    away. Used by pos_receipt_view() below; deliberately NOT used inside
    build_sale_receipt_data() itself, since that function also backs the
    POST /api/v1/sales/ response (api/views.py), which needs the precise
    "850.00"-style value, not this display-only rounding."""
    from decimal import Decimal

    d = Decimal(str(amount)).quantize(Decimal('0.01'))
    if d == d.to_integral_value():
        return str(d.to_integral_value())
    return f'{d:.2f}'


def format_quantity_display(value):
    """Trims trailing zeros for a QUANTITY display on the receipt's
    "@<unit price>*<qty> <unit>" line (e.g. "2" not "2.000", "0.5" not
    "0.500", "0.335" stays "0.335") -- never used for money, which
    always keeps a non-zero fraction at exactly 2dp (format_money_display
    above). Deliberately avoids Decimal.normalize() (which can flip a
    whole number like 20 into scientific notation, "2E+1")."""
    from decimal import Decimal

    d = Decimal(str(value))
    if d == d.to_integral_value():
        return str(d.to_integral_value())
    return f'{d:f}'.rstrip('0').rstrip('.')


_DEVANAGARI_DIGITS = str.maketrans('0123456789', '०१२३४५६७८९')


def to_devanagari_digits(text):
    """Converts only ASCII 0-9 to Devanagari digits (०-९) -- every other
    character (letters, dashes, punctuation) passes through unchanged.
    Used on the printed receipt for shop_phone/pan_vat_number only; Sale
    No. is shown exactly as stored (Latin), and date/time stay in Latin
    digits too (see pos_receipt_view()). Nothing in the POS payment
    panel/API uses this at all."""
    return str(text).translate(_DEVANAGARI_DIGITS)


def build_sale_receipt_data(sale):
    """Everything a receipt (templates/pos_receipt.html, pos_receipt_view()
    below) or the sale-completion API response (POSSaleView.post(),
    api/views.py) needs beyond the handful of keys POSSaleView already
    returned before this -- derived entirely from `sale`'s own persisted
    rows (POSSaleLine/POSSalePayment/POSSale fields), never from any
    create-time-only local variable, so a replay of the same
    client_sale_id (which just re-fetches the same existing POSSale,
    nothing new created) returns byte-identical data to the original
    call, and a reprint always matches what was shown at sale time.

    unit/unit_price per line are DERIVED, not stored directly on
    POSSaleLine -- cart_snapshot's own unit_name (only ever set for a
    fixed_quantity line sold by a ProductSellingUnit) is cross-referenced
    by position, since create_pos_sale_lines() creates one POSSaleLine
    per cart_snapshot entry in that same order (POSSaleLine.Meta.ordering
    = ['id'], ids assigned in that same enumerate() order) -- this is the
    one place that ordering guarantee is relied on. unit_price itself is
    always line_total/quantity, the only historically-accurate per-unit
    price available (cart_snapshot itself never stored a price -- see
    ProductOrder.cart_snapshot's own help_text for the same reasoning)."""
    from decimal import Decimal

    cart_snapshot = sale.cart_snapshot or []
    lines_data = []
    for index, line in enumerate(sale.lines.select_related('product', 'variant').all()):
        product = line.product
        snap = cart_snapshot[index] if index < len(cart_snapshot) else {}
        if product.pricing_mode == 'fixed_weight':
            unit = 'animal'
        elif snap.get('unit_name'):
            unit = snap['unit_name']
        elif product.pricing_mode == 'variable_weight':
            unit = product.weight_unit_label or 'kg'
        else:
            unit = 'pc'

        name = product.name
        if line.variant_id and line.variant:
            name = f'{name} ({line.variant.weight}kg)'

        unit_price = (line.line_total / line.quantity) if line.quantity else line.line_total
        lines_data.append({
            'name': name,
            'quantity': str(line.quantity),
            'unit': unit,
            'unit_price': str(unit_price.quantize(Decimal('0.01'))),
            'line_total': str(line.line_total),
        })

    payments_data = [
        {'method': p.method, 'amount': str(p.amount)}
        for p in sale.payments.all()
    ]

    # Explicitly quantized here (unlike lines_data/payments_data above,
    # which always come from a fresh sale.lines.all()/sale.payments.all()
    # query either way) -- sale.vat_amount/exempt_value are read straight
    # off `sale` itself, which on the CREATE path is the in-memory
    # instance POSSale.objects.create() just returned (e.g. a bare
    # Decimal('0') literal, str() -> "0"), but on an idempotent REPLAY is
    # a genuinely DB-refetched instance (str() -> "0.00", the field's own
    # decimal_places). Without this, "byte-identical" would fail on
    # exactly this kind of value.
    return {
        'sale_id': sale.id,
        'created_at': sale.created_at.isoformat(),
        'cashier': sale.cashier.get_full_name() or sale.cashier.username,
        'customer_name': sale.customer.name if sale.customer_id else None,
        'lines': lines_data,
        'payments': payments_data,
        'vat_amount': str(Decimal(sale.vat_amount).quantize(Decimal('0.01'))),
        'exempt_value': str(Decimal(sale.exempt_value).quantize(Decimal('0.01'))),
        # Both None for a sale with no cash line, or one that predates
        # this field -- see POSSale.cash_tendered's own help_text.
        'cash_tendered': str(sale.cash_tendered.quantize(Decimal('0.01'))) if sale.cash_tendered is not None else None,
        'change_given': str(sale.change_given.quantize(Decimal('0.01'))) if sale.change_given is not None else None,
    }


# ══════════════════════════════════════════════════════════════
# POS Refunds
# ══════════════════════════════════════════════════════════════

def normalize_sale_number(raw):
    """Trim/uppercase a staff-typed or barcode-scanned sale number, adding
    the 'POS-' prefix back if it was left off. POSSale.sale_number is
    always stored as 'POS-' + 8 uppercase hex chars, but a keyboard-wedge
    barcode scan or a staff member typing it from a printed receipt can
    easily drop the prefix, add stray whitespace, or come through
    lowercase -- this is the one place that normalization happens, shared
    by the lookup endpoint and create_pos_refund() so both agree on what
    counts as "the same sale number"."""
    value = (raw or '').strip().upper()
    if value and not value.startswith('POS-'):
        value = 'POS-' + value
    return value


def allocate_sale_total_to_lines(sale, sale_lines=None):
    """Splits sale.total_amount across its own POSSaleLine rows,
    proportionally to each line's gross line_total, largest-remainder
    apportioned so the shares always sum to EXACTLY sale.total_amount
    regardless of rounding -- the LAST line absorbs whatever's left over.
    Same technique resolve_pos_combo_lines() already uses to split a
    combo's fixed price across its component lines.

    This is what lets a refund answer "what is this one line actually
    worth, out of what was actually paid" once a sale-level coupon
    discount/VAT/cash round-off has already been folded into
    total_amount -- line_total itself is the PRE-discount gross amount
    (see POSSaleLine's own docstring), so a line's fair share of the
    final total isn't simply its own line_total.

    Pass `sale_lines` (an already-fetched, sale.lines.all()-ordered list)
    when the caller already has one, to avoid a second query -- this never
    re-fetches its own. Returns {POSSaleLine.id: Decimal}, every value a
    whole rupee."""
    from decimal import Decimal, ROUND_HALF_UP

    lines = sale_lines if sale_lines is not None else list(sale.lines.all())
    if not lines:
        return {}

    gross_total = sum((line.line_total for line in lines), Decimal('0'))
    target = Decimal(str(sale.total_amount))
    if gross_total <= 0:
        # Degenerate -- shouldn't happen for a real sale (every line has a
        # positive line_total), but dividing by zero would be worse than
        # just handing the whole total to the first line.
        allocations = {line.id: Decimal('0') for line in lines}
        allocations[lines[0].id] = target
        return allocations

    allocations = {}
    running = Decimal('0')
    for index, line in enumerate(lines):
        if index == len(lines) - 1:
            share = target - running
        else:
            share = (Decimal(str(line.line_total)) / gross_total * target).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
            running += share
        allocations[line.id] = share
    return allocations


def _largest_remainder_shares(amount, count):
    """Splits a whole-rupee Decimal `amount` into `count` whole-rupee
    shares that sum to it exactly: every share is floor(amount/count), and
    the remainder (amount - floor*count, always below `count`) is added
    one rupee at a time to the LAST shares in the returned list, not the
    first -- so refunding units in their original order and stopping
    partway only ever takes the plain, un-bumped shares, and the bumped
    ("remainder") shares are only ever reached once every other unit has
    already been refunded. Used by create_pos_refund() to work out a
    partial refund's exact amount for a fixed_quantity line."""
    from decimal import Decimal

    amount = int(Decimal(str(amount)))
    base, remainder = divmod(amount, count)
    return [Decimal(base)] * (count - remainder) + [Decimal(base + 1)] * remainder


def get_pos_sale_refund_info(sale):
    """Everything the refund lookup page (and PosRefundLookupView,
    api/views.py) needs about one sale: its own identity/payment
    breakdown, each line's remaining refundable quantity/amount, and any
    refunds already recorded against it. Deliberately shares
    allocate_sale_total_to_lines() with create_pos_refund() itself, so
    what the UI shows as "refundable" can never drift from what that
    function will actually accept.

    is_partial (quantity-picker allowed, 0 up to remaining) is true only
    for a plain fixed_quantity line that ISN'T part of a combo -- a
    variable_weight line, a fixed_weight animal, or ANY line that's part
    of a combo/bundle group (regardless of its own pricing_mode) is
    whole-line-only, per this feature's spec. Combo membership is read
    from sale.cart_snapshot (cross-referenced by POSITION with
    sale.lines.all(), same technique build_sale_receipt_data() already
    uses) since POSSaleLine itself doesn't store combo_instance_id."""
    from decimal import Decimal
    from django.db.models import Sum

    cart_snapshot = sale.cart_snapshot or []
    sale_lines = list(sale.lines.select_related('product', 'variant').all())
    allocations = allocate_sale_total_to_lines(sale, sale_lines)

    lines_data = []
    for index, line in enumerate(sale_lines):
        snap = cart_snapshot[index] if index < len(cart_snapshot) else {}
        product = line.product
        is_combo = bool(snap.get('combo_instance_id'))
        is_animal = product.pricing_mode == 'fixed_weight'
        is_partial = (not is_combo) and product.pricing_mode == 'fixed_quantity'

        if is_animal:
            unit_label = 'animal'
        elif snap.get('unit_name'):
            unit_label = snap['unit_name']
        elif product.pricing_mode == 'variable_weight':
            unit_label = product.weight_unit_label or 'kg'
        else:
            unit_label = 'pc'

        name = product.name
        if line.variant_id and line.variant:
            name = f'{name} ({line.variant.weight}kg)'

        refunded_agg = line.refund_lines.aggregate(qty=Sum('quantity'), amt=Sum('amount'))
        already_refunded_qty = refunded_agg['qty'] or Decimal('0')
        already_refunded_amt = refunded_agg['amt'] or Decimal('0')
        allocated = allocations.get(line.id, Decimal('0'))
        remaining_qty = line.quantity - already_refunded_qty

        lines_data.append({
            'sale_line_id': line.id,
            'product_id': product.id,
            'variant_id': line.variant_id,
            'name': name,
            'combo_instance_id': snap.get('combo_instance_id'),
            'pricing_mode': product.pricing_mode,
            'is_partial': is_partial,
            'unit_label': unit_label,
            'original_quantity': str(line.quantity),
            'already_refunded_quantity': str(already_refunded_qty),
            'remaining_quantity': str(remaining_qty),
            'allocated_amount': str(allocated),
            'already_refunded_amount': str(already_refunded_amt),
            'remaining_amount': str(allocated - already_refunded_amt),
            'disposition_options': ['restock'] if is_animal else ['restock', 'discard'],
            'fully_refunded': remaining_qty <= 0,
        })

    refunds_data = [{
        'refund_number': r.refund_number,
        'created_at': r.created_at.isoformat(),
        'amount': str(r.total_amount),
        'method': r.method,
        'reason': r.reason,
        'created_by': r.created_by.get_full_name() or r.created_by.username,
    } for r in sale.refunds.select_related('created_by').all()]

    payments_data = [{'method': p.method, 'amount': str(p.amount)} for p in sale.payments.all()]
    has_credit_line = any(p['method'] == 'credit' for p in payments_data)
    total_refunded = sum((Decimal(r['amount']) for r in refunds_data), Decimal('0'))

    return {
        'sale_number': sale.sale_number,
        'created_at': sale.created_at.isoformat(),
        'cashier': sale.cashier.get_full_name() or sale.cashier.username,
        'customer_id': sale.customer_id,
        'customer_name': sale.customer.name if sale.customer_id else None,
        'has_credit_line': has_credit_line,
        'payments': payments_data,
        'total_amount': str(sale.total_amount),
        'total_refunded': str(total_refunded),
        'fully_refunded': total_refunded >= Decimal(str(sale.total_amount)),
        'lines': lines_data,
        'refunds': refunds_data,
    }


def create_pos_refund(*, sale_number, selections, method, reason, note, operator_user, client_refund_id):
    """Sole entry point for completing a POS refund -- called by
    PosRefundCreateView (api/views.py), the only caller, same one-shared-
    function shape as create_pos_sale()/price_pos_cart_line().

    selections: [{'sale_line_id': <POSSaleLine.id>, 'quantity': <Decimal-able>,
    'disposition': 'restock'|'discard'}, ...] -- one entry per POSSaleLine
    being refunded. A combo/bundle's "single checkbox" in the UI expands
    to one selection per component POSSaleLine client-side; this function
    has no notion of a "combo group" at all, it just validates each
    selection against its own sale_line independently (including the
    whole-line-only rule, which it re-derives the same way
    get_pos_sale_refund_info() does).

    Idempotent on client_refund_id: a repeat arrival returns the existing
    Refund immediately, re-validating nothing and creating nothing new --
    same reasoning as create_pos_sale()'s client_sale_id handling.

    Money: each line's amount is its share of allocate_sale_total_to_lines()
    (i.e. of what was actually paid, after any coupon/VAT/round-off),
    never list/catalogue price. A whole-line refund takes exactly
    (that line's allocated share) minus (whatever of it, if anything, was
    already refunded) -- since a whole-line can only ever be refunded
    once in full (enforced below), this is always just the full
    allocated share on its one and only refund. A partial (fixed_quantity,
    non-combo) refund splits the line's allocated share into one
    whole-rupee share per base unit (_largest_remainder_shares(), remainder
    on the LAST units) and takes exactly the shares for the units this
    request is consuming, continuing on from however many units were
    already refunded. Together these guarantee: refunds on a sale never
    exceed its total (every line's own shares are a true partition of its
    allocated amount, which itself is a true partition of the sale total),
    and refunding every line in full reproduces the sale total exactly.

    Stock: each refunded line appends a 'return' InventoryMovement
    restoring exactly the refunded quantity (the specific variant, for an
    animal). disposition='discard' additionally appends a 'waste'
    movement of the SAME quantity right after -- net stock effect zero,
    but the waste is recorded, same as the spec's "Back to stock"/
    "Discard" choice. 'discard' is never valid for a fixed_weight line
    (checked below). Both movements go through full_clean() (so
    InventoryMovement.clean()'s own negative-stock guard runs) and are
    created inside this function's own transaction.atomic(), same
    strict-mode convention as create_inventory_movements_from_snapshot(
    strict=True) elsewhere in this file.

    Remaining-quantity validation happens TWICE: once up front (so a
    hopeless request fails fast with a clear message before anything is
    staged) and ONCE MORE inside the transaction, against a freshly
    re-queried already-refunded aggregate, immediately before each line's
    own write -- so two refund attempts racing for the same remaining
    quantity can't both succeed (the second one's inside-transaction
    re-check sees the first one's already-committed RefundLine row).

    Credit: method='credit' requires sale.customer_id (checked below) and
    records the money back the same way CreditRepayView already does -- a
    CreditTransaction(transaction_type='repayment', amount=total,
    recorded_by=operator_user), related_pos_sale left blank (a
    "standalone" repayment in that model's own terms -- see
    CreditTransaction's docstring). It reduces Customer.outstanding_
    balance() exactly the way an ordinary repayment would, with no floor
    at zero (same as a repayment), since nothing in that model enforces
    one either. UNLIKE an ordinary repayment, this one DOES set
    related_refund=refund -- no real money changed hands here, just a
    balance adjustment, and shop/pl_report.py relies on that field to
    exclude it from cash_collected (see CreditTransaction.related_refund's
    own docstring).

    Telegram: sent once, best-effort, only on an actual CREATE (never on
    an idempotent replay) -- see shop/emails.py's send_telegram(), used
    with its default raise_on_failure=False so a Telegram outage can never
    block or roll back an otherwise-valid refund.

    Returns (refund, created)."""
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
    from django.core.exceptions import ValidationError
    from django.db import transaction
    from django.db.models import Sum
    from .emails import send_telegram
    from .models import CreditTransaction, InventoryMovement, POSSale, POSSaleLine, Refund, RefundLine

    existing = Refund.objects.filter(client_refund_id=client_refund_id).first()
    if existing:
        return existing, False

    if not selections:
        raise POSSaleValidationError('Select at least one line to refund.')

    valid_methods = dict(Refund.METHOD_CHOICES)
    if method not in valid_methods:
        raise POSSaleValidationError('Choose a valid refund method.')

    valid_reasons = dict(Refund.REASON_CHOICES)
    if reason not in valid_reasons:
        raise POSSaleValidationError('Choose a valid refund reason.')
    note = (note or '').strip()
    if reason == 'other' and not note:
        raise POSSaleValidationError('Add a note describing the reason when "Other" is chosen.')

    normalized_number = normalize_sale_number(sale_number)
    try:
        sale = POSSale.objects.select_related('customer').get(sale_number=normalized_number)
    except POSSale.DoesNotExist:
        raise POSSaleValidationError('Sale not found. Check the sale number and try again.', status=404)

    if method == 'credit' and not sale.customer_id:
        raise POSSaleValidationError('This sale has no customer on it, so it can\'t be credited back.')

    cart_snapshot = sale.cart_snapshot or []
    sale_lines = list(sale.lines.select_related('product', 'variant').all())
    line_by_id = {line.id: line for line in sale_lines}
    index_by_line_id = {line.id: index for index, line in enumerate(sale_lines)}
    allocations = allocate_sale_total_to_lines(sale, sale_lines)

    # First pass -- parse and sanity-check every selection, and fail fast
    # on anything that can never succeed (a bad line id, a stale/garbage
    # quantity, a whole-line request for less than the full line, a
    # discard on an animal) before opening any transaction. Remaining-
    # quantity itself is checked again below, inside the transaction, since
    # THAT number is the one that can change between this check and the
    # actual write.
    seen_line_ids = set()
    parsed = []
    for sel in selections:
        try:
            sale_line_id = int(sel.get('sale_line_id'))
        except (TypeError, ValueError):
            raise POSSaleValidationError('One of the selected lines is invalid.')
        if sale_line_id in seen_line_ids:
            raise POSSaleValidationError('Each line can only appear once in a single refund.')
        seen_line_ids.add(sale_line_id)

        sale_line = line_by_id.get(sale_line_id)
        if not sale_line:
            raise POSSaleValidationError('One of the selected lines does not belong to this sale.')

        try:
            qty = Decimal(str(sel.get('quantity')))
        except (InvalidOperation, TypeError, ValueError):
            raise POSSaleValidationError(f'{sale_line.product.name}: invalid refund quantity.')
        if qty <= 0:
            raise POSSaleValidationError(f'{sale_line.product.name}: refund quantity must be greater than zero.')

        snap = cart_snapshot[index_by_line_id[sale_line_id]] if index_by_line_id[sale_line_id] < len(cart_snapshot) else {}
        is_combo = bool(snap.get('combo_instance_id'))
        product = sale_line.product
        is_whole_line_only = is_combo or product.pricing_mode in ('variable_weight', 'fixed_weight')
        if is_whole_line_only and qty != sale_line.quantity:
            raise POSSaleValidationError(
                f'{product.name}: this line can only be refunded in full, not partially.'
            )

        disposition = sel.get('disposition') or 'restock'
        if disposition not in ('restock', 'discard'):
            raise POSSaleValidationError(f'{product.name}: choose a valid disposition.')
        if disposition == 'discard' and product.pricing_mode == 'fixed_weight':
            raise POSSaleValidationError(f'{product.name}: an animal can only go back to stock, not be discarded.')

        parsed.append({
            'sale_line': sale_line, 'product': product, 'variant': sale_line.variant,
            'qty': qty, 'disposition': disposition, 'is_whole_line_only': is_whole_line_only,
        })

    try:
        with transaction.atomic():
            refund = Refund.objects.create(
                sale=sale, created_by=operator_user, method=method, reason=reason,
                note=note, total_amount=Decimal('0'), client_refund_id=client_refund_id,
            )
            total_refund_amount = Decimal('0')
            for item in parsed:
                sale_line = item['sale_line']
                product = item['product']
                qty = item['qty']

                # The re-check this function's own docstring promises --
                # freshly re-aggregated INSIDE the transaction, immediately
                # before this line's write, so a second refund racing for
                # the same remaining quantity (or a double-submit of the
                # same request under two different client_refund_ids) can't
                # both succeed.
                refunded_so_far = sale_line.refund_lines.aggregate(
                    qty=Sum('quantity'), amt=Sum('amount'),
                )
                already_refunded_qty = refunded_so_far['qty'] or Decimal('0')
                already_refunded_amt = refunded_so_far['amt'] or Decimal('0')
                remaining_qty = sale_line.quantity - already_refunded_qty
                if qty > remaining_qty:
                    raise POSSaleValidationError(
                        f'{product.name}: only {remaining_qty} left to refund on this line '
                        f'(already refunded {already_refunded_qty}).'
                    )

                allocated = allocations.get(sale_line.id, Decimal('0'))
                if item['is_whole_line_only']:
                    amount = allocated - already_refunded_amt
                else:
                    original_qty = sale_line.quantity
                    if original_qty != original_qty.to_integral_value():
                        raise POSSaleValidationError(f'{product.name}: cannot compute a per-unit refund share.')
                    shares = _largest_remainder_shares(allocated, int(original_qty))
                    start = int(already_refunded_qty)
                    end = start + int(qty)
                    amount = sum(shares[start:end], Decimal('0'))

                description = product.name
                if sale_line.variant_id and sale_line.variant:
                    description = f'{description} ({sale_line.variant.weight}kg)'

                RefundLine.objects.create(
                    refund=refund, sale_line=sale_line, product=product, variant=sale_line.variant,
                    description=description, quantity=qty, amount=amount, disposition=item['disposition'],
                )

                return_movement = InventoryMovement(
                    product=product, variant=sale_line.variant, movement_type='return', source='pos',
                    quantity=qty, related_pos_sale=sale,
                    note=f'Refund {refund.refund_number} ({sale.sale_number})',
                )
                return_movement.full_clean()
                return_movement.save()

                if item['disposition'] == 'discard':
                    waste_movement = InventoryMovement(
                        product=product, variant=sale_line.variant, movement_type='waste', source='pos',
                        quantity=qty, related_pos_sale=sale,
                        note=f'Refund {refund.refund_number} ({sale.sale_number}) — discarded',
                    )
                    waste_movement.full_clean()
                    waste_movement.save()

                total_refund_amount += amount

            if total_refund_amount <= 0:
                raise POSSaleValidationError('Nothing to refund.')

            refund.total_amount = total_refund_amount
            refund.save(update_fields=['total_amount'])

            if method == 'credit':
                CreditTransaction.objects.create(
                    customer=sale.customer, amount=total_refund_amount,
                    transaction_type='repayment', recorded_by=operator_user,
                    related_refund=refund,
                )
    except ValidationError as e:
        message = '; '.join(e.messages) if hasattr(e, 'messages') else str(e)
        raise POSSaleValidationError(f'Could not process this refund: {message}', status=409)
    except POSSaleValidationError:
        raise
    except Exception:
        raise POSSaleValidationError(
            'Could not complete this refund — nothing was recorded. Please try again.'
        )

    send_telegram(
        '💸 <b>POS refund processed</b>\n'
        f'Refund: {refund.refund_number} (sale {sale.sale_number})\n'
        f'Amount: Rs. {refund.total_amount}\n'
        f'Method: {valid_methods[method]}\n'
        f'Reason: {valid_reasons[reason]}\n'
        f'Staff: {operator_user.get_full_name() or operator_user.username}'
    )

    return refund, True


def pos_service_worker(request):
    """Serves static/js/pos-sw.js at /pos/service-worker.js -- NOT through
    Django's normal static-files pipeline, and deliberately not staff-only
    (a service worker request has no session cookie context worth gating,
    and browsers won't send credentials for it anyway).

    This has to be a real view under /pos/ rather than a plain static file
    under /static/js/, because a service worker's effective scope can
    never exceed the directory its own script URL lives in unless the
    response sends a Service-Worker-Allowed header -- and PythonAnywhere's
    static-file mapping (the Web tab UI) has no way to attach a custom
    header to one specific file. Reading the source directly from
    static/js/pos-sw.js (not STATIC_ROOT/collectstatic output) means this
    works identically in local dev and in production without depending on
    collectstatic having been run for this one file.
    """
    from pathlib import Path
    from django.conf import settings
    from django.http import Http404, HttpResponse

    sw_path = Path(settings.BASE_DIR) / 'static' / 'js' / 'pos-sw.js'
    try:
        content = sw_path.read_text(encoding='utf-8')
    except FileNotFoundError:
        raise Http404()

    response = HttpResponse(content, content_type='application/javascript')
    response['Service-Worker-Allowed'] = '/pos/'
    response['Cache-Control'] = 'no-cache'  # staff should get SW updates on next load, not a stale cached copy
    return response


@staff_member_required
def pos_view(request):
    """The shop POS screen. Staff-only (Django's own is_staff flag — same
    login as admin, no separate token/auth system needed)."""
    from . import batch_report
    from .models import BusinessSettings, Category, CropBatch, Product, POSSale, get_live_coupons

    def fmt_decimal(value):
        # str(value.normalize()) alone turns a whole number like 200.00
        # into scientific notation ("2E+2") -- Decimal's own quirk, not
        # something worth pulling in a new dependency to avoid.
        if value == value.to_integral_value():
            return str(value.to_integral_value())
        return str(value.normalize())

    def discount_text(c):
        # Human-readable discount, derived straight from the model's own
        # fields (discount_type/discount_value/max_discount_amount) -- no
        # separate "display label" field exists or is being added.
        if c.discount_type == 'percent':
            text = f'{fmt_decimal(c.discount_value)}% off'
            if c.max_discount_amount:
                text += f' (up to Rs. {fmt_decimal(c.max_discount_amount)})'
            return text
        return f'Rs. {fmt_decimal(c.discount_value)} off'

    def coupon_entry(c):
        return {
            'code': c.code,
            'description': c.description or c.festival_name or '',
            'discount_text': discount_text(c),
            # Decimal, not float -- so a JS string compare against the
            # live cart subtotal (also formatted to 2dp) never hits a
            # binary-float rounding mismatch at the picker's eligibility
            # check. str() keeps DecimalField's own 2dp exactly.
            'min_order_amount': str(c.min_order_amount),
        }

    def top_level_category(category):
        # The POS category row shows broad groups (Fruits, Vegetables, ...),
        # not the finer subcategories the shop site uses (Mangoes, Lychee,
        # ... under Fruits) -- walk up to whichever ancestor has no parent.
        while category.parent_id:
            category = category.parent
        return category

    products = Product.objects.filter(is_available=True).select_related('category', 'category__parent')
    # Below-direct-cost warning (season/batch costing) -- staff-only, see
    # pos_view's own return value below. One query up front for which
    # products even have a CropBatch at all, so the FIFO walk in
    # batch_report.next_batch_cost_per_kg() only ever runs for those,
    # not for every product on the screen.
    products_with_batches = set(CropBatch.objects.values_list('product_id', flat=True).distinct())
    products_data = []
    for p in products:
        cost_per_kg = batch_report.next_batch_cost_per_kg(p) if p.id in products_with_batches else None
        entry = {
            'id': p.id,
            'name': p.name,
            'category': top_level_category(p.category).name if p.category else 'Other',
            'pricing_mode': p.pricing_mode,
            'price': str(p.price) if p.price is not None else None,
            'price_unit': p.price_unit or '',
            'weight_step': str(p.weight_step) if p.weight_step else None,
            'weight_unit_label': p.weight_unit_label or 'kg',
            'weight_entry_mode': p.weight_entry_mode,
            'barcode': p.barcode or '',
            'image': p.main_image.url if p.main_image else '',
            # POS Phase B: lets the frontend mirror create_pos_sale()'s
            # taxable/exempt split for a live tax-box preview while
            # shopping, before any POSSale row exists to read it from.
            'is_taxable': p.is_taxable,
            # Season/batch costing's below-direct-cost warning -- staff-
            # only (this whole view is @staff_member_required), never
            # added to the public shop/offers pages or the public API
            # (api/serializers.py's ProductSerializer has no such field).
            # None whenever this product has no batch, or the batch FIFO
            # would draw from next has 0 harvested_kg -- see
            # batch_report.next_batch_cost_per_kg()'s own docstring.
            'cost_per_kg': str(cost_per_kg) if cost_per_kg is not None else None,
        }
        if p.pricing_mode == 'fixed_weight':
            entry['variants'] = [
                {
                    'id': v.id,
                    'weight': str(v.weight),
                    'label': v.label or '',
                    'total_price': str(v.total_price()),
                }
                for v in p.available_variants()
            ]
        if p.pricing_mode == 'fixed_quantity':
            units = p.available_selling_units()
            if units:
                entry['units'] = [
                    {
                        'id': u.id,
                        'name': u.name,
                        'label': u.get_name_display(),
                        'price': str(u.price),
                        'is_default': u.is_default,
                        # Stock is always tracked in the product's own base
                        # counting unit (see create_inventory_movements_from_
                        # snapshot()) -- the cart-side stock-limit check needs
                        # this to convert e.g. "1 Crate" into "30 pieces"
                        # before comparing against /api/v1/pos/stock/'s
                        # current_stock, which is itself always in base units.
                        'quantity_in_base_units': str(u.quantity_in_base_units),
                    }
                    for u in units
                ]
        products_data.append(entry)

    # Every top-level category a product could belong to (via itself or any
    # subcategory), independent of whether anything in it is currently in
    # stock — a category must never disappear from the row just because
    # it's temporarily sold out. (Previously derived from products_data
    # itself, which only ever contained is_available=True products, so an
    # out-of-stock category would silently vanish entirely; it also used
    # to list subcategories like "Mangoes" alongside top-level ones like
    # "Fruits" instead of grouping under it, which doesn't match the POS
    # screen's flat category row.)
    categories_with_products = Category.objects.filter(products__isnull=False).select_related('parent').distinct()
    top_level_ids_with_products = {top_level_category(c).id for c in categories_with_products}
    categories = list(
        Category.objects.filter(parent__isnull=True, id__in=top_level_ids_with_products)
        .order_by('order', 'name').values_list('name', flat=True)
    )
    if Product.objects.filter(category__isnull=True).exists():
        categories.append('Other')

    vat_settings = BusinessSettings.get_solo()

    # Coupon picker (staff-only -- this whole view is @staff_member_required,
    # and this list is embedded only in pos.html's own server-rendered
    # payload, the same way PRODUCTS/CATEGORIES already are, never through a
    # public page or the public /api/v1/coupons/ endpoint, which has its own
    # separate, unrelated get_live_coupons() call for the public offers
    # page's coupon display). Reuses the exact is_live() check (active,
    # within date range, under its use cap) the website checkout and
    # /api/v1/coupons/ already use, so this list only ever shows a coupon
    # currently actually usable at checkout -- never expired/inactive/used
    # up, and never invented eligibility logic of its own.
    coupons_data = [coupon_entry(c) for c in get_live_coupons()]

    # POS payment panel's shop-info + payment-QR data, read as POS_BUSINESS
    # in templates/pos.html (openPaymentQr() etc. -- see BusinessSettings'
    # own docstring in shop/models.py). ImageKitStorage stores the field's
    # value as ImageKit's own absolute URL already (see
    # shop/imagekit_storage.py), so .url just returns that back -- same
    # "field.url if field else ''" shape every other main_image-style
    # lookup in this file already uses (e.g. the products_data loop above).
    business_data = {
        'shopName': vat_settings.shop_name,
        'shopAddress': vat_settings.shop_address,
        'shopPhone': vat_settings.shop_phone,
        'panVat': vat_settings.pan_vat_number,
        'receiptFooter': vat_settings.receipt_footer,
        'qr': {
            'esewa': vat_settings.esewa_qr.url if vat_settings.esewa_qr else '',
            'khalti': vat_settings.khalti_qr.url if vat_settings.khalti_qr else '',
            'bank_transfer': vat_settings.bank_qr.url if vat_settings.bank_qr else '',
        },
    }
    # Passed as plain data and rendered with Django's json_script filter
    # in pos.html, which escapes </script>/<>& -- product/category/coupon
    # names and the business fields are free-text admin input, so a name
    # containing "</script><script>..." must never break out of the JSON
    # block in the staff POS page (the old |safe + json.dumps did not
    # escape it).
    return render(request, 'pos.html', {
        'products_data': products_data,
        'categories': categories,
        'categories_data': categories,
        'coupons_data': coupons_data,
        'business_data': business_data,
        'payment_methods': POSSale.PAYMENT_METHOD_CHOICES,
        'is_vat_enabled': vat_settings.is_vat_enabled,
        'vat_rate': VAT_RATE,
        # Same check, reused for the Wholesale toggle's visibility — see
        # CLAUDE.md: wholesale sales must use the SAME owner/manager gate
        # as the Reports dashboard, enforced again server-side in
        # create_pos_sale() (this is only ever a UI convenience).
        'is_owner_or_manager': _is_owner_or_manager(request.user),
    })


@staff_member_required
@xframe_options_sameorigin
def pos_receipt_view(request, sale_number):
    """Printable receipt for a completed POS sale -- GET /pos/receipt/
    <sale_number>/, url name 'pos_receipt'. Reachable by any staff login,
    not scoped to whoever actually rang the sale up, since this is also
    the reprint path (see shop/admin.py's POSSaleAdmin.receipt_link()).
    ?width=58 switches the print CSS to a 58mm roll; anything else
    (including no param) uses 80mm.

    @xframe_options_sameorigin overrides the site-wide X-Frame-Options:
    DENY (XFrameOptionsMiddleware, farmsite/settings.py) specifically
    for this view -- templates/pos.html's "Print bill" loads this URL
    into a same-origin hidden <iframe> to print it (printReceiptViaIframe()),
    which DENY silently blocked. Scoped to this view only; the refund
    slip is never loaded in an iframe and keeps the global DENY.

    Uses build_sale_receipt_data() -- the exact same helper
    POSSaleView.post() (api/views.py) uses for its own response -- so
    this always shows exactly what the original sale-completion response
    already returned, and a reprint later is never out of sync with it.
    Every amount is pre-formatted here via format_money_display() (no
    ".00" on whole rupees, no currency prefix except the TOTAL row's
    literal "रू/RS" -- see the template); `sale` itself is also passed
    into the template context so {% if %} checks on discount/round-off
    can test the real Decimal's truthiness, not a formatted string
    (which, being non-empty, would be truthy even for "0").

    Cash received/change due: shown via cash_tendered_display/
    change_given_display, derived from POSSale.cash_tendered/change_given
    (both persisted at create_pos_sale() time -- see that function). Only
    rendered when cash_tendered is actually set AND there was real change
    (change_given > 0); null for any sale with no cash line, an exact-cash
    sale, or one that predates this field, in which case the template
    shows nothing extra, exactly as before this feature existed."""
    from decimal import Decimal
    from django.utils import timezone
    from .models import BusinessSettings, POSSale, POSSalePayment
    from .bs_calendar import ad_to_bs, BSDateOutOfRangeError

    payment_method_labels = dict(POSSalePayment.METHOD_CHOICES)

    sale = get_object_or_404(
        POSSale.objects.select_related('cashier', 'customer'), sale_number=sale_number
    )
    data = build_sale_receipt_data(sale)
    business = BusinessSettings.get_solo()

    subtotal = sum((Decimal(line['line_total']) for line in data['lines']), Decimal('0'))
    lines_display = [{
        'name': line['name'],
        'line_total': format_money_display(line['line_total']),
        # "@<unit price>*<qty> <unit>" -- for a variable_weight line, unit
        # is already the product's own weight_unit_label and quantity is
        # already the weight itself (see build_sale_receipt_data()), so
        # this one format covers "use the weight with its unit" for free.
        'detail': f"@{format_money_display(line['unit_price'])}*{format_quantity_display(line['quantity'])} {line['unit']}",
    } for line in data['lines']]
    payments_display = [{
        'method_label': payment_method_labels.get(p['method'], p['method']),
        'amount': format_money_display(p['amount']),
    } for p in data['payments']]

    created_at_local = timezone.localtime(sale.created_at)
    try:
        bs_year, bs_month, bs_day = ad_to_bs(created_at_local.date())
        date_display = f'{bs_year:04d}/{bs_month:02d}/{bs_day:02d}'
    except BSDateOutOfRangeError:
        # Falls back to the plain A.D. calendar date in the same slot --
        # never raises, never blocks the receipt from rendering.
        date_display = created_at_local.strftime('%Y/%m/%d')

    # "Credit due" (the customer's current, all-time outstanding balance,
    # not just this sale's own credit portion) -- an addition beyond what
    # the receipt showed before this task, since there was no such figure
    # on it previously; shown only when THIS sale actually had a credit
    # payment line (sale.customer_id alone doesn't imply that -- a
    # wholesale buyer paying entirely in cash also has customer_id set).
    has_credit_line = any(p['method'] == 'credit' for p in data['payments'])
    customer_outstanding_balance = (
        format_money_display(sale.customer.outstanding_balance())
        if has_credit_line and sale.customer_id else None
    )

    vat_amount_decimal = Decimal(data['vat_amount'])

    # No "Round off" row on the receipt -- it must show what the
    # customer actually paid, not the pre-rounding arithmetic. Subtotal
    # shows the ROUNDED total (matching sale.total_amount exactly)
    # whenever there's no discount; with a discount, Subtotal/Discount
    # stay as the plain pre-round figures (per spec) and the rounding
    # gap is simply not shown anywhere. कर स. मूल्य always absorbs the
    # round-off: data['exempt_value'] is the pre-round required_total
    # whenever VAT is off (the only state this project currently uses --
    # BusinessSettings.is_vat_enabled, see create_pos_sale()), so adding
    # round_off_amount to it always reproduces total_amount exactly,
    # regardless of discount. Item line amounts are untouched (still
    # their own exact, pre-round totals).
    has_discount = bool(sale.discount_amount)
    subtotal_display = format_money_display(sale.total_amount if not has_discount else subtotal)
    exempt_value_display = format_money_display(Decimal(data['exempt_value']) + sale.round_off_amount)

    # Cash received/change rows -- only shown when there's actually
    # change to report (see pos_receipt_view()'s own docstring above).
    show_cash_tendered = sale.cash_tendered is not None and sale.change_given is not None and sale.change_given > 0
    cash_tendered_display = format_money_display(sale.cash_tendered) if show_cash_tendered else None
    change_given_display = format_money_display(sale.change_given) if show_cash_tendered else None

    def image_url(field):
        return field.url if field else ''

    qr_website_url = image_url(business.qr_website)
    qr_tiktok_url = image_url(business.qr_tiktok)
    qr_facebook_url = image_url(business.qr_facebook)

    width_mm = 58 if request.GET.get('width') == '58' else 80
    # The 80mm driver's actual printable area is narrower than the full
    # page (confirmed on a real Zy-Q821/"POS-80C" printer: content sitting
    # in the outer ~4mm on each side got clipped at Chrome print scale
    # 100%) -- @page stays the full width_mm below so the OS/driver still
    # sees "80mm paper", but the receipt's own content is narrower and
    # centred inside it via --receipt-print-width (see the template). The
    # 58mm roll wasn't reported as clipped, so its content width is left
    # equal to the page width, unchanged -- only routed through the same
    # variable for consistency/future tuning.
    content_width_mm = 72 if width_mm == 80 else width_mm
    # Confirmed on the same real printer: even after narrowing to 72mm,
    # the content still sits ~4mm too far right (~12mm blank on the left,
    # ~3mm on the right) -- the 72mm box itself needs to shift left within
    # the full 80mm page, not just narrow. Left unshifted (0) for the
    # 58mm roll, which wasn't reported as misaligned.
    content_shift_mm = -4 if width_mm == 80 else 0

    # Display-only -- the barcode below still encodes sale.sale_number in
    # FULL (never this stripped form), so it always scans back to the
    # exact real value regardless of what's shown next to it.
    sale_number_display = (
        sale.sale_number[len('POS-'):] if sale.sale_number.startswith('POS-') else sale.sale_number
    )
    cashier_first_name = data['cashier'].split()[0] if data['cashier'] else ''

    # On-screen only (see templates/pos_receipt.html's own print-hiding
    # rule for this) -- lets staff reach a refund's slip straight from
    # the sale it was against, without first having to know/re-enter the
    # refund number. Never shown in the printed receipt itself.
    refunds = list(sale.refunds.all())

    return render(request, 'pos_receipt.html', {
        'business': business,
        'sale': sale,
        'refunds': refunds,
        # Shown as-is (Latin characters) on the receipt -- no Devanagari
        # digit conversion for Sale No., unlike shop_phone/pan_vat_number
        # below.
        'sale_number': sale.sale_number,
        'sale_number_display': sale_number_display,
        'logo_url': image_url(business.receipt_logo),
        'flag_url': image_url(business.receipt_flag),
        'shop_phone_devanagari': to_devanagari_digits(business.shop_phone) if business.shop_phone else '',
        'pan_vat_devanagari': to_devanagari_digits(business.pan_vat_number) if business.pan_vat_number else '',
        'date_display': date_display,
        'time_display': created_at_local.strftime('%I:%M %p'),
        'cashier_first_name': cashier_first_name,
        'customer_name': data['customer_name'],
        'customer_outstanding_balance': customer_outstanding_balance,
        'lines': lines_display,
        'subtotal_display': subtotal_display,
        'discount_amount': format_money_display(sale.discount_amount),
        # Blank (not "0") when there's no tax yet, per the design.
        'vat_amount_display': format_money_display(vat_amount_decimal) if vat_amount_decimal else '',
        'exempt_value_display': exempt_value_display,
        'total': format_money_display(sale.total_amount),
        'payments': payments_display,
        'cash_tendered_display': cash_tendered_display,
        'change_given_display': change_given_display,
        'qr_website_url': qr_website_url,
        'qr_tiktok_url': qr_tiktok_url,
        'qr_facebook_url': qr_facebook_url,
        'has_any_social_qr': bool(qr_website_url or qr_tiktok_url or qr_facebook_url),
        'receipt_footer': business.receipt_footer,
        'width_mm': width_mm,
        'content_width_mm': content_width_mm,
        'content_shift_mm': content_shift_mm,
    })


@staff_member_required
def pos_refund_view(request):
    """Staff-only POS refund lookup/processing screen -- GET /pos/refund/,
    linked from templates/pos.html's own logout-col. Everything data-
    driven (sale lookup, line remaining-quantity/amount, submitting the
    refund) happens client-side against /api/v1/pos/refunds/lookup/ and
    /api/v1/pos/refunds/ -- this view only renders the page shell plus the
    two small fixed choice lists (Refund.METHOD_CHOICES/REASON_CHOICES) so
    the method/reason dropdowns don't need their own round trip."""
    from .models import Refund

    return render(request, 'pos_refund.html', {
        'method_choices': Refund.METHOD_CHOICES,
        'reason_choices': Refund.REASON_CHOICES,
    })


@staff_member_required
@xframe_options_sameorigin
def pos_refund_slip_view(request, refund_number):
    """Printable refund slip -- GET /pos/refund/<refund_number>/. Same
    overall shape/conventions as pos_receipt_view() (BS date via
    bs_calendar.ad_to_bs(), format_money_display() for whole-rupee
    display, 80mm default / ?width=58 for a 58mm roll, cashier shown by
    first name only, and now the SAME header/social-QR markup, via the
    shared templates/_receipt_header.html / _receipt_social_qr.html
    partials -- see those files' own comments) but for a Refund instead
    of a POSSale -- still no barcode, no thank-you line (neither was
    asked for here, see templates/pos_refund_slip.html).

    @xframe_options_sameorigin overrides the site-wide X-Frame-Options:
    DENY for this view only (same reasoning/scope as pos_receipt_view()
    above) -- templates/pos_refund.html's "Print refund slip" loads this
    URL into a hidden same-origin <iframe> to print it silently, which
    DENY would otherwise block outright."""
    from django.utils import timezone
    from .models import BusinessSettings, Refund
    from .bs_calendar import ad_to_bs, BSDateOutOfRangeError

    refund = get_object_or_404(
        Refund.objects.select_related('sale', 'created_by'), refund_number=refund_number
    )
    business = BusinessSettings.get_solo()

    created_at_local = timezone.localtime(refund.created_at)
    try:
        bs_year, bs_month, bs_day = ad_to_bs(created_at_local.date())
        date_display = f'{bs_year:04d}/{bs_month:02d}/{bs_day:02d}'
    except BSDateOutOfRangeError:
        date_display = created_at_local.strftime('%Y/%m/%d')

    sale_number = refund.sale.sale_number
    sale_number_display = sale_number[len('POS-'):] if sale_number.startswith('POS-') else sale_number
    cashier_name = refund.created_by.get_full_name() or refund.created_by.username
    cashier_first_name = cashier_name.split()[0] if cashier_name else ''

    def line_detail(line):
        # Weighed lines show the refunded weight with its unit (e.g.
        # "0.25 kg"), same as the sale receipt's own per-line detail --
        # "Qty: N" stays for everything else (fixed_quantity/fixed_weight).
        if line.product.pricing_mode == 'variable_weight':
            unit_label = line.product.weight_unit_label or 'kg'
            return f'{format_quantity_display(line.quantity)} {unit_label}'
        return f'Qty: {format_quantity_display(line.quantity)}'

    lines_display = [{
        'name': line.description,
        'detail': line_detail(line),
        'amount': format_money_display(line.amount),
    } for line in refund.lines.select_related('product').all()]

    def image_url(field):
        return field.url if field else ''

    qr_website_url = image_url(business.qr_website)
    qr_tiktok_url = image_url(business.qr_tiktok)
    qr_facebook_url = image_url(business.qr_facebook)

    width_mm = 58 if request.GET.get('width') == '58' else 80
    # Same real-printer-clipping/alignment fix as pos_receipt_view() above
    # -- see that function's comments for why 80mm narrows to 72mm of
    # actual content, shifted 4mm left within the full page, while 58mm
    # is left unchanged on both counts.
    content_width_mm = 72 if width_mm == 80 else width_mm
    content_shift_mm = -4 if width_mm == 80 else 0

    return render(request, 'pos_refund_slip.html', {
        'business': business,
        'refund': refund,
        'refund_number': refund.refund_number,
        'sale_number_display': sale_number_display,
        'logo_url': image_url(business.receipt_logo),
        'flag_url': image_url(business.receipt_flag),
        'shop_phone_devanagari': to_devanagari_digits(business.shop_phone) if business.shop_phone else '',
        'pan_vat_devanagari': to_devanagari_digits(business.pan_vat_number) if business.pan_vat_number else '',
        'date_display': date_display,
        'time_display': created_at_local.strftime('%I:%M %p'),
        'cashier_first_name': cashier_first_name,
        'lines': lines_display,
        'total': format_money_display(refund.total_amount),
        'method_label': dict(Refund.METHOD_CHOICES).get(refund.method, refund.method),
        'reason_label': dict(Refund.REASON_CHOICES).get(refund.reason, refund.reason),
        'qr_website_url': qr_website_url,
        'qr_tiktok_url': qr_tiktok_url,
        'qr_facebook_url': qr_facebook_url,
        'has_any_social_qr': bool(qr_website_url or qr_tiktok_url or qr_facebook_url),
        'width_mm': width_mm,
        'content_width_mm': content_width_mm,
        'content_shift_mm': content_shift_mm,
    })


def _is_owner_or_manager(user):
    """Same gate as api.permissions.IsOwnerOrManager -- kept as a tiny
    duplicate here rather than importing from the api app, since shop/
    has no existing dependency on api/ in either direction and this is
    one line of logic, not worth introducing one for."""
    if not (user.is_authenticated and user.is_staff):
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'profile', None)
    return bool(profile and profile.role in ('admin', 'manager'))


@staff_member_required
def dashboard_view(request):
    """The staff Reports & Dashboard screen at /dashboard/ -- server-
    rendered shell only (vanilla JS, no React/Next.js, see CLAUDE.md's
    Stack section); every number on the page is fetched client-side from
    the read-only /api/v1/reports/* endpoints. Gated twice, deliberately:
    @staff_member_required first (so a non-staff login gets Django's
    normal "you don't have permission" page, consistent with every other
    staff-only view in this project), then the owner/manager role check
    below (so a cashier-level staff account — which IS staff, for POS
    login — gets a clear, specific message instead of a blank or broken
    page). The API endpoints enforce the same role check independently
    (IsOwnerOrManager) — this view-level check is only for the page shell
    itself, not relied on for the actual data.

    Deliberately NOT inside /pos/: this page must never be cached or
    served by pos-sw.js (whose scope is /pos/ only, so this is already
    true by construction) and has no offline mode of its own -- a fetch
    failure here just shows a plain "needs a connection" message."""
    if not _is_owner_or_manager(request.user):
        from django.http import HttpResponseForbidden
        return HttpResponseForbidden(
            'The Reports dashboard is restricted to owner/manager accounts.'
        )
    return render(request, 'dashboard.html', {})


def line_subtotal(item):
    try:
        if not isinstance(item, dict):
            return 0
        price = float(item.get('price', 0) or 0)
        qty = int(item.get('qty', 0) or 0)
        if item.get('pricing_mode') == 'fixed_weight':
            # price is already the locked TOTAL for this specific animal —
            # weight here is informational only, not a multiplier.
            return price * qty
        weight = float(item['weight']) if item.get('weight') else 1
        return price * qty * weight
    except (KeyError, TypeError, ValueError):
        return 0


def cart_count(request):
    # Defensive: a single malformed/stale session cart line (leftover from
    # an older cart schema) must never take down cart_count, since it's
    # called on almost every cart action. Any line that doesn't look right
    # is just skipped instead of crashing the whole request.
    cart = get_cart(request)
    total = 0
    for item in cart.values():
        if not isinstance(item, dict):
            continue
        try:
            total += int(item.get('qty', 0) or 0)
        except (TypeError, ValueError):
            continue
    return total

def cart_total(request):
    cart = get_cart(request)
    return sum(line_subtotal(item) for item in cart.values())

def is_ajax(request):
    return request.headers.get('x-requested-with') == 'XMLHttpRequest'

def add_to_cart(request, product_id):
    from .models import Product
    try:
        product = Product.objects.public().get(id=product_id)
    except Product.DoesNotExist:
        if is_ajax(request):
            return JsonResponse({'status': 'error', 'message': 'This product is not available.'}, status=404)
        return redirect(request.META.get('HTTP_REFERER', '/shop/'))
    cart = get_cart(request)

    line_key, weight_str, qty_to_add, fixed_total = resolve_cart_line(request, product)
    mode = product.pricing_mode
    price_to_store = str(fixed_total) if fixed_total is not None else str(product.price)

    if line_key in cart:
        # Fixed-weight items are a single unique animal/listing — clicking
        # "Add to Cart" again on the same one shouldn't stack quantity.
        if mode != 'fixed_weight':
            cart[line_key]['qty'] = int(cart[line_key].get('qty', 0) or 0) + qty_to_add
    else:
        cart[line_key] = {
            'product_id': product_id,
            'name': product.name,
            'price': price_to_store,
            'price_unit': '(fixed price)' if mode == 'fixed_weight' else product.price_unit,
            'image': product.main_image.url if product.main_image else '',
            'slug': product.slug,
            'qty': 1 if mode == 'fixed_weight' else qty_to_add,
            'weight': weight_str,
            'pricing_mode': mode,
            'weight_step': str(product.weight_step) if mode == 'variable_weight' else None,
            'weight_unit_label': product.weight_unit_label if mode == 'variable_weight' else None,
        }
    save_cart(request, cart)
    if is_ajax(request):
        return JsonResponse({
            'status': 'ok',
            'count': cart_count(request),
            'line_key': line_key,
            'weight': weight_str,
            'qty': cart[line_key]['qty'],
            'subtotal': line_subtotal(cart[line_key]),
            'pricing_mode': mode,
            'weight_step': str(product.weight_step) if mode == 'variable_weight' else None,
            'weight_unit_label': product.weight_unit_label if mode == 'variable_weight' else None,
        })
    return redirect(request.META.get('HTTP_REFERER', '/shop/'))

def remove_from_cart(request, key):
    line_key = key
    cart = get_cart(request)
    if line_key in cart:
        del cart[line_key]
        save_cart(request, cart)
    if is_ajax(request):
        return JsonResponse({
            'status': 'ok',
            'removed_id': line_key,
            'cart_total': cart_total(request),
            'cart_count': cart_count(request),
        })
    return redirect('cart')

def update_cart(request, key):
    line_key = key
    cart = get_cart(request)
    try:
        qty = int(request.POST.get('qty', 1))
    except (TypeError, ValueError):
        qty = 1  # malformed input (e.g. stray "NaN") should never 500 the request

    existing = cart.get(line_key)
    is_locked = isinstance(existing, dict) and existing.get('pricing_mode') == 'fixed_weight'

    removed = False
    subtotal = 0
    if qty <= 0:
        if line_key in cart:
            del cart[line_key]
        removed = True
    elif is_locked:
        # Fixed-weight lines (goat/chicken) can't have their quantity changed —
        # only removed entirely (handled by the qty<=0 branch above).
        subtotal = line_subtotal(existing)
        qty = existing.get('qty', 1)
    else:
        if line_key in cart:
            cart[line_key]['qty'] = qty
            subtotal = line_subtotal(cart[line_key])
    save_cart(request, cart)
    if is_ajax(request):
        return JsonResponse({
            'status': 'ok',
            'removed': removed,
            'qty': qty if not removed else 0,
            'subtotal': subtotal,
            'cart_total': cart_total(request),
            'cart_count': cart_count(request),
        })
    return redirect('cart')

def update_cart_weight(request, line_key):
    """Change the weight on an existing weighted cart line. Because weight
    is part of the line's identity, this re-keys the line — and if another
    line already exists at that new weight, merges quantities into it
    rather than creating a duplicate row."""
    cart = get_cart(request)
    if line_key not in cart:
        if is_ajax(request):
            return JsonResponse({'status': 'error', 'message': 'Line not found'}, status=404)
        return redirect('cart')

    item = cart[line_key]
    if isinstance(item, dict) and item.get('pricing_mode') == 'fixed_weight':
        # Weight is locked for these — nothing to do.
        if is_ajax(request):
            return JsonResponse({'status': 'error', 'message': 'Weight is fixed for this item'}, status=400)
        return redirect('cart')

    from .models import Product
    product_id, _old_weight = parse_line_key(line_key)
    step = item.get('weight_step') if isinstance(item, dict) else None
    if not step:
        try:
            step = Product.objects.get(id=product_id).weight_step
        except Product.DoesNotExist:
            step = '0.50'
    new_weight_str = format_weight(request.POST.get('weight', step), step)
    new_line_key = make_line_key(product_id, new_weight_str)
    merged = False

    if new_line_key != line_key:
        if new_line_key in cart:
            cart[new_line_key]['qty'] += item['qty']
            del cart[line_key]
            merged = True
        else:
            item['weight'] = new_weight_str
            cart[new_line_key] = item
            del cart[line_key]

    save_cart(request, cart)
    final_item = cart[new_line_key]
    if is_ajax(request):
        return JsonResponse({
            'status': 'ok',
            'old_line_key': line_key,
            'new_line_key': new_line_key,
            'merged': merged,
            'qty': final_item['qty'],
            'weight': final_item['weight'],
            'subtotal': line_subtotal(final_item),
            'cart_total': cart_total(request),
            'cart_count': cart_count(request),
        })
    return redirect('cart')


# ─── SAVE FOR LATER (session-based, no login needed) ───────────

def get_saved(request):
    return request.session.get('saved', {})

def save_saved(request, saved):
    request.session['saved'] = saved
    request.session.modified = True

def toggle_save_for_later(request, key):
    """`key` is either a plain product id (saving straight from a shop/product
    card, no weight involved) or a composite line_key (saving a weighted
    line from the cart, e.g. '14_1.50') — parse_line_key() handles both."""
    from .models import Product
    product_id, weight_str = parse_line_key(key)
    cart = get_cart(request)
    saved = get_saved(request)

    if key in saved:
        # Un-saving is always allowed, even if the product has since been
        # hidden -- only SAVING a new (or now-hidden) one is refused below.
        del saved[key]
        is_saved = False
    else:
        try:
            product = Product.objects.public().get(id=product_id)
        except Product.DoesNotExist:
            if is_ajax(request):
                return JsonResponse({'status': 'error', 'message': 'This product is not available.'}, status=404)
            return redirect(request.META.get('HTTP_REFERER', '/shop/'))
        existing_cart_item = cart.get(key) if isinstance(cart.get(key), dict) else {}
        if key in cart:
            del cart[key]
            save_cart(request, cart)
        saved[key] = {
            'product_id': product_id,
            'name': product.name,
            'price': str(product.price),
            'price_unit': product.price_unit,
            'image': product.main_image.url if product.main_image else '',
            'slug': product.slug,
            'weight': weight_str,
            'pricing_mode': existing_cart_item.get('pricing_mode', product.pricing_mode),
            'weight_step': existing_cart_item.get('weight_step'),
            'weight_unit_label': existing_cart_item.get('weight_unit_label'),
        }
        is_saved = True

    save_saved(request, saved)

    if is_ajax(request):
        return JsonResponse({
            'status': 'ok',
            'saved': is_saved,
            'removed_from_cart': key not in cart,
            'cart_total': cart_total(request),
            'cart_count': cart_count(request),
            'item': saved.get(key),
        })
    return redirect(request.META.get('HTTP_REFERER', '/shop/'))

def move_to_cart(request, key):
    saved = get_saved(request)
    cart = get_cart(request)
    item_data = None
    if key in saved:
        item = saved.pop(key)
        if key in cart and isinstance(cart[key], dict):
            cart[key]['qty'] = int(cart[key].get('qty', 0) or 0) + 1
        else:
            cart[key] = {**item, 'qty': 1}
        item_data = cart[key]
        save_saved(request, saved)
        save_cart(request, cart)
    if is_ajax(request):
        return JsonResponse({
            'status': 'ok',
            'moved_id': key,
            'item': item_data,
            'cart_total': cart_total(request),
            'cart_count': cart_count(request),
        })
    return redirect('cart')

def remove_saved(request, key):
    saved = get_saved(request)
    if key in saved:
        del saved[key]
        save_saved(request, saved)
    if is_ajax(request):
        return JsonResponse({'status': 'ok', 'removed_id': key})
    return redirect('cart')


def cart_view(request):
    from .models import Product
    import random
    cart = get_cart(request)
    saved = get_saved(request)

    # Same reasoning as checkout()'s own cleanup -- a product can be
    # hidden after it was added to a cart that's been sitting open.
    hidden_ids = set(Product.objects.filter(hide_from_website=True).values_list('id', flat=True))
    dropped_hidden = False

    items = []
    total = 0
    cleaned_a_bad_line = False
    for line_key, item in list(cart.items()):
        if not isinstance(item, dict):
            # Stale/corrupted line from an older cart schema — drop it
            # instead of crashing the whole cart page.
            del cart[line_key]
            cleaned_a_bad_line = True
            continue
        if item.get('product_id') in hidden_ids:
            del cart[line_key]
            cleaned_a_bad_line = True
            dropped_hidden = True
            continue
        subtotal = line_subtotal(item)
        total += subtotal
        items.append({**item, 'id': line_key, 'subtotal': subtotal})
    if cleaned_a_bad_line:
        save_cart(request, cart)
    if dropped_hidden:
        messages.warning(request, 'One or more items in your cart are no longer available and have been removed.')

    saved_items = [{**item, 'id': key} for key, item in saved.items()]

    # Recommendations — exclude products already in cart/saved (weighted
    # lines have a composite key like "14_1.50", so pull the real
    # product id back out via parse_line_key before excluding).
    excluded_ids = set()
    for key in list(cart.keys()) + list(saved.keys()):
        pid, _weight = parse_line_key(key)
        if pid.isdigit():
            excluded_ids.add(int(pid))
    all_products = list(Product.objects.public().filter(is_available=True).exclude(id__in=excluded_ids))
    recommended_products = random.sample(all_products, min(6, len(all_products)))

    wishlist_items = []
    if request.user.is_authenticated:
        wishlist_items = Wishlist.objects.filter(user=request.user).select_related('product')

    return render(request, 'cart.html', {
        'items': items,
        'total': total,
        'count': cart_count(request),
        'saved_items': saved_items,
        'recommended_products': recommended_products,
        'wishlist_items': wishlist_items,
    })


def checkout(request):
    from .models import Coupon, Product
    from decimal import Decimal
    cart = get_cart(request)
    if not cart:
        return redirect('shop')

    # A product can become hidden (hide_from_website) after it was added
    # to a session cart that's been sitting open for a while -- checked
    # here, not just at add-to-cart time, so a stale line can never
    # become an order line or a stock movement. One bulk query, not one
    # per line.
    hidden_ids = set(Product.objects.filter(hide_from_website=True).values_list('id', flat=True))
    dropped_hidden = False

    items = []
    subtotal = 0
    has_offer_items = False
    cleaned_a_bad_line = False
    for line_key, item in list(cart.items()):
        if not isinstance(item, dict):
            del cart[line_key]
            cleaned_a_bad_line = True
            continue
        if item.get('product_id') in hidden_ids:
            del cart[line_key]
            cleaned_a_bad_line = True
            dropped_hidden = True
            continue
        item_subtotal = line_subtotal(item)
        subtotal += item_subtotal
        if item.get('is_offer'):
            has_offer_items = True
        items.append({**item, 'id': line_key, 'subtotal': item_subtotal})
    if cleaned_a_bad_line:
        save_cart(request, cart)
    if dropped_hidden:
        messages.warning(request, 'One or more items in your cart are no longer available and have been removed.')

    # ── Coupon handling ──────────────────────────────────────
    # Coupon can arrive via ?coupon=CODE (Apply button) or the hidden
    # field carried through on the POST (Place Order button).
    coupon_code = (request.GET.get('coupon') or request.POST.get('coupon_code') or '').strip().upper()
    coupon_applied = False
    coupon_error = None
    discount_amount = Decimal('0')
    coupon_obj = None

    if coupon_code:
        try:
            coupon_obj = Coupon.objects.get(code=coupon_code)
            if not coupon_obj.is_live():
                coupon_error = "This coupon has expired or is no longer active."
            elif Decimal(str(subtotal)) < coupon_obj.min_order_amount:
                coupon_error = f"Minimum order of Rs. {coupon_obj.min_order_amount:.0f} required for this coupon."
            else:
                discount_amount = coupon_obj.calculate_discount(subtotal)
                coupon_applied = True
        except Coupon.DoesNotExist:
            coupon_error = "Invalid coupon code."

    total = float(Decimal(str(subtotal)) - discount_amount)

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        address = request.POST.get('address', '').strip()
        message = request.POST.get('message', '').strip()

        product_list = ', '.join([
            f"{i['name']} ({i['weight']}kg) x{i['qty']}" if i.get('weight') else f"{i['name']} x{i['qty']}"
            for i in items
        ])
        if coupon_applied:
            product_list += f" | Coupon: {coupon_code} (-Rs.{discount_amount:.0f})"

        # Structured snapshot for the "Reorder" button — just enough to
        # re-add the same lines later (product + weight + qty), not the
        # historical price, since a reorder should use CURRENT pricing.
        cart_snapshot = [
            {
                'product_id': i.get('product_id'),
                'weight': i.get('weight'),
                'qty': i.get('qty'),
                'variant_id': extract_variant_id(i.get('id', '')),
            }
            for i in items if i.get('product_id')
        ]

        order = ProductOrder.objects.create(
            name=name,
            email=email,
            phone=phone,
            address=address,
            product_interest=product_list,
            message=message,
            cart_snapshot=cart_snapshot,
        )

        create_order_inventory_movements(order, 'sale')

        if coupon_applied and coupon_obj:
            coupon_obj.used_count += 1
            coupon_obj.save(update_fields=['used_count'])

        try:
            send_order_received_email(order)
        except Exception:
            pass

        request.session['cart'] = {}
        request.session.modified = True

        return render(request, 'success.html', {'order': order})

    initial = {}
    if request.user.is_authenticated:
        initial['name'] = request.user.get_full_name()
        initial['email'] = request.user.email

    # Simple recommendations: products not already in the cart
    cart_ids = set()
    for key in cart.keys():
        pid, _weight = parse_line_key(key)
        if pid.isdigit():
            cart_ids.add(int(pid))
    recommended_products = Product.objects.exclude(id__in=cart_ids).order_by('?')[:8]

    return render(request, 'checkout.html', {
        'items': items,
        'subtotal': subtotal,
        'total': total,
        'initial': initial,
        'coupon_code': coupon_code,
        'coupon_applied': coupon_applied,
        'coupon_error': coupon_error,
        'discount_amount': discount_amount,
        'has_offer_items': has_offer_items,
        'recommended_products': recommended_products,
    })


# ─── SHOP PAGE ───────────────────────────────────────────────

def shop(request):
    from .models import Product, Category, Offer

    def get_all_ids(cat):
        ids = [cat.id]
        for sub in cat.subcategories.all():
            ids.append(sub.id)
            for subsub in sub.subcategories.all():
                ids.append(subsub.id)
        return ids

    def get_count(cat):
        return Product.objects.public().filter(category__id__in=get_all_ids(cat)).count()

    cat_id = request.GET.get('cat')
    selected_category = None
    products = Product.objects.public().order_by('name')

    if cat_id:
        try:
            selected_category = Category.objects.get(id=cat_id)
            products = products.filter(category__id__in=get_all_ids(selected_category))
        except Category.DoesNotExist:
            pass

    main_categories = Category.objects.filter(parent=None).prefetch_related(
        'subcategories__subcategories'
    )

    cat_tree = []
    for cat in main_categories:
        subs = []
        for sub in cat.subcategories.all():
            subsubs = [{'obj': ss, 'count': Product.objects.public().filter(category=ss).count()}
                       for ss in sub.subcategories.all()]
            subs.append({'obj': sub, 'count': get_count(sub), 'children': subsubs})
        cat_tree.append({'obj': cat, 'count': get_count(cat), 'children': subs})

    # Underlying product ids only (composite weight keys like "14_1.50"
    # would never match `product.id in saved_ids` on the shop template).
    saved_ids = []
    for key in get_saved(request).keys():
        pid, _weight = parse_line_key(key)
        if pid.isdigit():
            saved_ids.append(int(pid))

    # Check for active offers
    from django.utils import timezone
    now = timezone.now()
    has_active_offers = Offer.objects.filter(
        is_active=True, start_date__lte=now, end_date__gte=now
    ).exists()

    # For fixed-weight products (goat/chicken), each Product can now have
    # several weight rows (ProductVariant) instead of needing a separate
    # Product per size. Attach a price range computed from those rows so the
    # shop card can show "Rs. 9,750–13,000 · 2 sizes available".
    products = products.prefetch_related('variants')
    for p in products:
        p.variant_count = 0
        if p.pricing_mode == 'fixed_weight':
            avail = p.available_variants()
            if avail:
                prices = [v.total_price() for v in avail]
                p.variant_count = len(avail)
                p.price_range_low = min(prices)
                p.price_range_high = max(prices)

    wishlist_ids = []
    if request.user.is_authenticated:
        wishlist_ids = list(Wishlist.objects.filter(user=request.user).values_list('product_id', flat=True))

    return render(request, 'shop.html', {
        'products': products,
        'cat_tree': cat_tree,
        'selected_category': selected_category,
        'total_count': Product.objects.public().count(),
        'saved_ids': saved_ids,
        'wishlist_ids': wishlist_ids,
        'has_active_offers': has_active_offers,
    })


@login_required(login_url='login')
def offers(request):
    from .models import Offer, get_live_coupons
    from django.utils import timezone
    now = timezone.now()

    live_offers = Offer.objects.filter(
        is_active=True, start_date__lte=now, end_date__gte=now
    ).exclude(discount_type='combo')

    combo_offers = Offer.objects.filter(
        is_active=True, start_date__lte=now, end_date__gte=now, discount_type='combo'
    )

    # Festival coupons currently live (e.g. Dashain, Tihar)
    live_coupons = get_live_coupons()

    discount_offers = []
    for offer in live_offers:
        # get_products() itself must stay unfiltered -- the POS (both
        # retail and wholesale) reuses it via resolve_pos_offer_discount()
        # and must keep applying offers to hidden products normally.
        # This public-facing page is the one place that needs to hide them.
        for product in offer.get_products():
            if product.hide_from_website:
                continue
            if not product.price or product.price <= 0:
                continue
            offer_price = offer.discounted_price(product.price)
            if offer.discount_type == 'percent':
                discount_percent = int(offer.discount_value)
            else:
                # fixed amount -> compute equivalent percent for the ribbon
                discount_percent = int(round((float(offer.discount_value) / float(product.price)) * 100))
            discount_offers.append({
                'id': product.id,
                'name': product.name,
                'slug': product.slug,
                'main_image': product.main_image,
                'original_price': product.price,
                'offer_price': offer_price,
                'price_unit': product.price_unit,
                'discount_percent': discount_percent,
                'is_available': product.is_available,
            })

    bundle_deals = []
    for offer in combo_offers:
        bundle_items = list(offer.bundle_items.select_related('product').all())
        if not bundle_items:
            continue
        # A combo's items are fixed as a set -- can't drop just the hidden
        # one, so the whole deal is skipped on this public page if any of
        # its products are hidden (the POS's own combo pricing is untouched).
        if any(bi.product.hide_from_website for bi in bundle_items):
            continue

        original_total = offer.get_bundle_natural_total()
        bundle_price = offer.combo_price or original_total
        savings_percent = 0
        if original_total > 0:
            savings_percent = int(round((1 - (float(bundle_price) / float(original_total))) * 100))

        items = []
        for bi in bundle_items:
            unit_label = (bi.product.price_unit or '').replace('per ', '').strip() or 'unit'
            qty_str = f"{float(bi.quantity):g} {unit_label}"
            items.append({'name': bi.product.name, 'qty': qty_str})

        whatsapp_msg = f"Hello Angan Baari! I want to order the {offer.title} Bundle."

        bundle_deals.append({
            'title': offer.title,
            'subtitle': offer.description,
            'badge_label': '🎁 Combo Deal',
            'items': items,
            'bundle_price': bundle_price,
            'original_price': original_total,
            'savings_percent': savings_percent,
            'whatsapp_message': whatsapp_msg,
        })

    return render(request, 'offers.html', {
        'discount_offers': discount_offers,
        'bundle_deals': bundle_deals,
        'live_coupons': live_coupons,
    })

def add_to_cart_offer(request, product_id):
    """Add to cart with a discounted price from offers page. Offer pricing is
    a login-only perk — regular (non-offer) shopping stays open to everyone.

    The price is always recomputed here from a currently-live Offer in the
    database — any `offer_price` the client posts is ignored outright (it
    used to be trusted as-is, which let a tampered form value add an item at
    any price). Same principle as resolve_pos_offer_discount() (the POS
    path, shop/views.py), re-implemented independently here rather than
    shared with it, since that function is POS-specific (raises
    POSSaleValidationError) and this view has its own error-response style
    to match instead."""
    if not request.user.is_authenticated:
        return redirect(f"{reverse('login')}?next={reverse('offers')}")

    from .models import Offer, Product
    from django.utils import timezone
    try:
        product = Product.objects.public().get(id=product_id)
    except Product.DoesNotExist:
        if is_ajax(request):
            return JsonResponse({'status': 'error', 'message': 'This product is not available.'}, status=404)
        return redirect('offers')
    cart = get_cart(request)

    line_key, weight_str, qty_to_add, fixed_total = resolve_cart_line(request, product)
    mode = product.pricing_mode
    base_price = str(fixed_total) if fixed_total is not None else str(product.price)

    # Find a currently-live, non-combo offer that actually includes this
    # product -- same membership rule resolve_pos_offer_discount() uses
    # (`product in offer.get_products()`), just not shared with it.
    now = timezone.now()
    offer_price = None
    for offer in Offer.objects.filter(
        is_active=True, start_date__lte=now, end_date__gte=now,
    ).exclude(discount_type='combo'):
        if product in offer.get_products():
            offer_price = offer.discounted_price(base_price)
            break

    if offer_price is None:
        if is_ajax(request):
            return JsonResponse({'status': 'error', 'message': 'This offer is no longer available.'}, status=400)
        return redirect('offers')

    price_to_use = str(offer_price)

    if line_key in cart:
        if mode != 'fixed_weight':
            cart[line_key]['qty'] = int(cart[line_key].get('qty', 0) or 0) + qty_to_add
        if float(offer_price) < float(cart[line_key].get('price', 0) or 0):
            cart[line_key]['price'] = price_to_use
            cart[line_key]['original_price'] = base_price
            cart[line_key]['is_offer'] = True
    else:
        cart[line_key] = {
            'product_id': product_id,
            'name': product.name,
            'price': price_to_use,
            'original_price': base_price,
            'price_unit': '(fixed price)' if mode == 'fixed_weight' else product.price_unit,
            'image': product.main_image.url if product.main_image else '',
            'slug': product.slug,
            'qty': 1 if mode == 'fixed_weight' else qty_to_add,
            'weight': weight_str,
            'is_offer': True,
            'pricing_mode': mode,
            'weight_step': str(product.weight_step) if mode == 'variable_weight' else None,
            'weight_unit_label': product.weight_unit_label if mode == 'variable_weight' else None,
        }
    save_cart(request, cart)
    return redirect(request.META.get('HTTP_REFERER', '/shop/'))