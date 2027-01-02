from django.conf import settings
from django.shortcuts import render, redirect
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.models import User
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib import messages
from django.db.models import Q
from django.utils.http import url_has_allowed_host_and_scheme
from rest_framework.authtoken.models import Token
from .models import ProductOrder, Wishlist, get_live_coupons
from .emails import send_resend_email
from .password_reset import get_user_for_password_reset_token, make_password_reset_token


def signup(request):
    if request.user.is_authenticated:
        return redirect('shop')
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        # Lowercase: username=email, and login must not depend on how the
        # customer happened to capitalise at signup vs login.
        email = request.POST.get('email', '').strip().lower()
        password = request.POST.get('password', '').strip()
        confirm = request.POST.get('confirm_password', '').strip()

        if not all([name, email, password, confirm]):
            messages.error(request, 'Please fill in all fields.')
        elif password != confirm:
            messages.error(request, 'Passwords do not match.')
        elif len(password) < 8:
            messages.error(request, 'Password must be at least 8 characters.')
        elif User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email)).exists():
            messages.error(request, 'An account with this email already exists.')
        else:
            first_name = name.split()[0]
            last_name = ' '.join(name.split()[1:]) if len(name.split()) > 1 else ''
            user = User.objects.create_user(
                username=email,
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
            )
            login(request, user)
            # Send welcome email
            try:
                send_resend_email(
                    to=email,
                    subject='🌿 Welcome to Angan Baari!',
                    body=f'''नमस्ते {name}! 🌿

Welcome to Angan Baari (आँगन बारी)!

Your account has been created successfully.
You can now track your orders and shop easily.

🛒 Start shopping:
{settings.FRONTEND_BASE_URL}/

📱 Questions? WhatsApp us:
https://wa.me/9779821497981

With love,
Angan Baari Team 🌱
Bhulka Danda, Rupandehi, Nepal'''
                )
            except Exception:
                pass
            messages.success(request, f'Welcome, {first_name}! Your account has been created.')
            return redirect('shop')

    return render(request, 'auth/signup.html')


def login_view(request):
    if request.user.is_authenticated:
        return redirect('shop')
    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '').strip()
        # Case-insensitive email lookup, then authenticate with the
        # account's actual username (covers pre-normalisation accounts
        # whose username keeps its signup capitalisation).
        account = User.objects.filter(
            Q(email__iexact=email) | Q(username__iexact=email),
        ).order_by('id').first()
        user = authenticate(
            request,
            username=account.username if account else email,
            password=password,
        )
        if user:
            login(request, user)
            # "Remember me" — unchecked means the session ends when the
            # browser closes; checked keeps Django's normal long-lived session.
            if not request.POST.get('remember_me'):
                request.session.set_expiry(0)
            next_url = request.GET.get('next', '/shop/')
            # Only same-host (in practice relative) targets: an unchecked
            # ?next=https://evil.example/ turned the real login page into
            # a phishing springboard.
            if not url_has_allowed_host_and_scheme(
                next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                next_url = '/shop/'
            return redirect(next_url)
        else:
            messages.error(request, 'Invalid email or password.')
    return render(request, 'auth/login.html')


def logout_view(request):
    logout(request)
    return redirect('shop')


@login_required
def profile(request):
    # By user FK only, never by email: there is no email verification, so
    # an account registered with someone else's email (e.g. the address
    # they used at guest checkout) must not expose their order history.
    # Same rule the API profile already follows.
    orders = ProductOrder.objects.filter(user=request.user).order_by('-ordered_at')
    wishlist_items = Wishlist.objects.filter(user=request.user).select_related('product')
    live_coupons = get_live_coupons()
    return render(request, 'auth/profile.html', {
        'orders': orders,
        'wishlist_items': wishlist_items,
        'live_coupons': live_coupons,
    })


@login_required
def edit_profile(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        email = request.POST.get('email', '').strip().lower()

        if not name or not email:
            messages.error(request, 'Name and email cannot be empty.')
        elif User.objects.filter(
            Q(email__iexact=email) | Q(username__iexact=email),
        ).exclude(id=request.user.id).exists():
            messages.error(request, 'Another account already uses that email.')
        else:
            parts = name.split()
            request.user.first_name = parts[0]
            request.user.last_name = ' '.join(parts[1:]) if len(parts) > 1 else ''
            # Changing email also changes username, since signup uses email as username.
            request.user.email = email
            request.user.username = email
            request.user.save()
            messages.success(request, 'Profile updated successfully.')
        return redirect('profile')
    return redirect('profile')


@login_required
def change_password(request):
    if request.method == 'POST':
        form = PasswordChangeForm(user=request.user, data=request.POST)
        if form.is_valid():
            user = form.save()
            # Keeps the user logged in after the password hash changes,
            # instead of forcing them to log back in immediately.
            update_session_auth_hash(request, user)
            # Revoke the API token: it isn't derived from the password, so
            # a leaked token would otherwise survive the password change.
            # (The API change-password endpoint rotates and returns a new
            # token; this session page has nowhere to hand one back, so
            # the next API login simply mints a fresh token.)
            Token.objects.filter(user=user).delete()
            messages.success(request, 'Password changed successfully.')
        else:
            # Surface the first validation error (wrong old password, passwords
            # don't match, too weak/common, etc.) rather than a generic message.
            for field_errors in form.errors.values():
                for error in field_errors:
                    messages.error(request, error)
                break
        return redirect('profile')
    return redirect('profile')


def forgot_password(request):
    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        user = User.objects.filter(email__iexact=email).order_by('id').first()
        if user:
            # Signed, 1-hour expiry, single-use (shop/password_reset.py) --
            # no per-process cache, so the link works whichever worker
            # serves the reset-confirm request.
            token = make_password_reset_token(user)
            reset_link = f'{settings.SITE_BASE_URL}/account/reset-password/{token}/'
            send_resend_email(
                to=email,
                subject='🔑 Reset Your Password — Angan Baari',
                body=f'''नमस्ते {user.first_name}! 🌿

You requested a password reset for your Angan Baari account.

Click the link below to reset your password:
{reset_link}

This link expires in 1 hour.

If you did not request this, please ignore this email.

Angan Baari Team 🌱'''
            )
        # Always show success to prevent email enumeration
        messages.success(request, 'If an account exists with that email, a reset link has been sent.')
        return redirect('forgot_password')
    return render(request, 'auth/forgot_password.html')


def reset_password(request, token):
    user = get_user_for_password_reset_token(token)
    if user is None:
        messages.error(request, 'This reset link is invalid or has expired.')
        return redirect('forgot_password')

    if request.method == 'POST':
        password = request.POST.get('password', '').strip()
        confirm = request.POST.get('confirm_password', '').strip()
        if password != confirm:
            messages.error(request, 'Passwords do not match.')
        elif len(password) < 8:
            messages.error(request, 'Password must be at least 8 characters.')
        else:
            user.set_password(password)
            user.save()
            # Signed token is single-use by construction (password
            # fingerprint); revoke the API token too, so a leaked token
            # doesn't survive the reset meant to recover the account.
            Token.objects.filter(user=user).delete()
            messages.success(request, 'Password reset successfully! Please login.')
            return redirect('login')
    return render(request, 'auth/reset_password.html', {'token': token})