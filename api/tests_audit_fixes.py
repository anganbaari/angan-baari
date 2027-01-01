"""Regression tests for the 2027-01-01 bug audit fixes.

Covers: staff-only ABMS bridge (Critical), order qty/weight/cart caps
(High), traditional profile page not leaking orders by email (High),
scoped throttles (High), signed password-reset tokens + token revocation
on reset/change (Medium), email case normalisation (Medium), open
redirect after login (Medium), unconfigured email/Telegram early-return
and lazy ImageKit client (Medium).
"""
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from shop.models import Category, InventoryMovement, Product, ProductOrder
from shop.password_reset import make_password_reset_token


class AuditFixBase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.category = Category.objects.create(name='Audit Test', order=1)
        self.product = Product.objects.create(
            name='Audit Jar', slug='audit-jar', category=self.category,
            description='test', price=Decimal('250.00'),
            pricing_mode='fixed_quantity',
        )
        InventoryMovement.objects.create(
            product=self.product, movement_type='harvest', source='admin',
            quantity=Decimal('10'),
        )
        self.customer = User.objects.create_user(
            username='customer@example.com', email='customer@example.com',
            password='customer-p4ssword',
        )
        self.customer_token = Token.objects.create(user=self.customer)
        self.staff = User.objects.create_user(
            username='abms-staff', password='staff-p4ssword', is_staff=True,
        )
        self.staff_token = Token.objects.create(user=self.staff)

    def as_customer(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.customer_token.key}')

    def as_staff(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.staff_token.key}')


class BridgeStaffOnlyTests(AuditFixBase):
    """Critical: a customer token from public signup must not reach the
    ABMS bridge; a staff token still works on all four views."""

    def test_customer_forbidden_on_all_four_bridge_views(self):
        self.as_customer()
        responses = [
            self.client.post(reverse('api_inventory_movement_create'), {
                'product': self.product.id, 'movement_type': 'waste',
                'source': 'abms', 'quantity': '10',
            }, format='json'),
            self.client.get(reverse('api_inventory_stock', args=[self.product.id])),
            self.client.post(reverse('api_costs_batches_sync'), {
                'abms_id': 'b_audit', 'code': 'audit-2027-01',
                'cost_centre': 'crop:tomato', 'start_date': '2027-01-01',
            }, format='json'),
            self.client.post(reverse('api_costs_sync'), {
                'entries': [], 'assets': [],
            }, format='json'),
        ]
        for response in responses:
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        # Stock untouched by the rejected waste movement.
        self.assertEqual(
            InventoryMovement.current_stock(self.product), Decimal('10'),
        )

    def test_staff_still_works_on_all_four_bridge_views(self):
        self.as_staff()
        movement = self.client.post(reverse('api_inventory_movement_create'), {
            'product': self.product.id, 'movement_type': 'harvest',
            'source': 'abms', 'quantity': '5',
        }, format='json')
        self.assertEqual(movement.status_code, status.HTTP_201_CREATED, movement.data)

        stock = self.client.get(reverse('api_inventory_stock', args=[self.product.id]))
        self.assertEqual(stock.status_code, status.HTTP_200_OK)
        self.assertEqual(stock.data['current_stock'], '15.000')

        batch = self.client.post(reverse('api_costs_batches_sync'), {
            'abms_id': 'b_audit_staff', 'code': 'audit-staff-2027-01',
            'cost_centre': 'crop:tomato', 'start_date': '2027-01-01',
        }, format='json')
        self.assertEqual(batch.status_code, status.HTTP_201_CREATED, batch.data)

        costs = self.client.post(reverse('api_costs_sync'), {
            'entries': [], 'assets': [],
        }, format='json')
        self.assertEqual(costs.status_code, status.HTTP_200_OK)


class OrderCapTests(AuditFixBase):
    """High: huge qty/weight/cart must be rejected, not poison the ledger."""

    def order_payload(self, cart):
        return {
            'name': 'Guest', 'email': 'guest@example.com',
            'phone': '9800000000', 'address': 'Somewhere', 'cart': cart,
        }

    def test_huge_qty_order_rejected_400(self):
        response = self.client.post(
            reverse('v1_order_create'),
            self.order_payload([{'product_id': self.product.id, 'qty': 1000000}]),
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(ProductOrder.objects.exists())
        self.assertEqual(
            InventoryMovement.current_stock(self.product), Decimal('10'),
        )

    def test_huge_weight_and_oversized_cart_rejected_400(self):
        response = self.client.post(
            reverse('v1_order_create'),
            self.order_payload([{
                'product_id': self.product.id, 'qty': 1, 'weight': '100000',
            }]),
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.post(
            reverse('v1_order_create'),
            self.order_payload(
                [{'product_id': self.product.id, 'qty': 1}] * 101,
            ),
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(ProductOrder.objects.exists())

    def test_huge_qty_cart_quote_rejected_400(self):
        response = self.client.post(
            reverse('v1_cart_quote'),
            {'lines': [{'product_id': self.product.id, 'quantity': 1000000}]},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_movement_quantity_guard_skips_unrecordable_quantity(self):
        # Defence in depth on the website snapshot path itself, even if a
        # snapshot with an absurd quantity somehow exists already.
        from shop.views import create_inventory_movements_from_snapshot
        created = create_inventory_movements_from_snapshot(
            [{'product_id': self.product.id, 'qty': 1000000, 'weight': None,
              'variant_id': None}],
            'sale', source='website',
        )
        self.assertEqual(created, {})
        self.assertEqual(
            InventoryMovement.current_stock(self.product), Decimal('10'),
        )


class ProfileEmailLeakTests(AuditFixBase):
    """High: /account/profile/ must match orders by user, not email."""

    def test_profile_does_not_show_order_matched_only_by_email(self):
        victim_order = ProductOrder.objects.create(
            name='Victim', email=self.customer.email, phone='9800000000',
            address='Victim Secret Address', product_interest='Audit Jar x1',
            user=None,  # guest checkout with the attacker's signup email
        )
        own_order = ProductOrder.objects.create(
            name='Customer', email='other@example.com', phone='9800000000',
            address='Own Address', product_interest='Audit Jar x1',
            user=self.customer,
        )
        self.client.force_login(self.customer)
        response = self.client.get(reverse('profile'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        orders = list(response.context['orders'])
        self.assertEqual([o.id for o in orders], [own_order.id])
        self.assertNotIn(victim_order.id, [o.id for o in orders])
        self.assertNotContains(response, 'Victim Secret Address')


class EmailCaseTests(AuditFixBase):
    """Medium: signup lowercases, login is case-insensitive."""

    def test_mixed_case_signup_then_lowercase_login(self):
        signup = self.client.post(reverse('v1_auth_signup'), {
            'name': 'Mixed Case', 'email': 'Mixed@Example.COM',
            'password': 'a-strong-p4ssword',
            'confirm_password': 'a-strong-p4ssword',
        }, format='json')
        self.assertEqual(signup.status_code, status.HTTP_201_CREATED, signup.data)
        user = User.objects.get(email='mixed@example.com')
        self.assertEqual(user.username, 'mixed@example.com')

        login = self.client.post(reverse('v1_auth_login'), {
            'email': 'mixed@example.com', 'password': 'a-strong-p4ssword',
        }, format='json')
        self.assertEqual(login.status_code, status.HTTP_200_OK, login.data)

    def test_legacy_mixed_case_account_can_login_lowercase(self):
        User.objects.create_user(
            username='Legacy@Example.com', email='Legacy@Example.com',
            password='legacy-p4ssword',
        )
        login = self.client.post(reverse('v1_auth_login'), {
            'email': 'legacy@example.com', 'password': 'legacy-p4ssword',
        }, format='json')
        self.assertEqual(login.status_code, status.HTTP_200_OK, login.data)


class OpenRedirectTests(AuditFixBase):
    """Medium: ?next= must not redirect off-site after login."""

    def test_external_next_is_blocked_relative_next_works(self):
        response = self.client.post(
            reverse('login') + '?next=https://evil.example.com/phish',
            {'email': 'customer@example.com', 'password': 'customer-p4ssword'},
        )
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response.url, '/shop/')

        self.client.logout()
        response = self.client.post(
            reverse('login') + '?next=//evil.example.com/phish',
            {'email': 'customer@example.com', 'password': 'customer-p4ssword'},
        )
        self.assertEqual(response.url, '/shop/')

        self.client.logout()
        response = self.client.post(
            reverse('login') + '?next=/shop/',
            {'email': 'customer@example.com', 'password': 'customer-p4ssword'},
        )
        self.assertEqual(response.url, '/shop/')


class PasswordResetRevocationTests(AuditFixBase):
    """Medium: signed reset tokens, single-use, API token revoked."""

    def test_reset_revokes_api_token_and_token_is_single_use(self):
        reset_token = make_password_reset_token(self.customer)
        response = self.client.post(reverse('v1_auth_password_reset_confirm'), {
            'token': reset_token, 'password': 'brand-new-p4ssword',
            'confirm_password': 'brand-new-p4ssword',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(Token.objects.filter(user=self.customer).exists())

        replay = self.client.post(reverse('v1_auth_password_reset_confirm'), {
            'token': reset_token, 'password': 'another-p4ssword',
            'confirm_password': 'another-p4ssword',
        }, format='json')
        self.assertEqual(replay.status_code, status.HTTP_400_BAD_REQUEST)

    def test_tampered_reset_token_rejected(self):
        reset_token = make_password_reset_token(self.customer)
        response = self.client.post(reverse('v1_auth_password_reset_confirm'), {
            'token': reset_token + 'x', 'password': 'brand-new-p4ssword',
            'confirm_password': 'brand-new-p4ssword',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(Token.objects.filter(user=self.customer).exists())


class ThrottleTests(AuditFixBase):
    """High: scoped throttles actually limit the public auth endpoints."""

    def test_login_throttle_returns_429(self):
        # ScopedRateThrottle binds THROTTLE_RATES at import time, so
        # override_settings(REST_FRAMEWORK=...) alone can't retune it in a
        # test -- patch the class attribute the throttle reads per request.
        from rest_framework.throttling import ScopedRateThrottle
        rates = dict(settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'])
        rates['auth_login'] = '2/min'
        cache.clear()
        try:
            with patch.object(ScopedRateThrottle, 'THROTTLE_RATES', rates):
                for _ in range(2):
                    response = self.client.post(reverse('v1_auth_login'), {
                        'email': 'customer@example.com',
                        'password': 'wrong-password',
                    }, format='json')
                    self.assertEqual(
                        response.status_code, status.HTTP_400_BAD_REQUEST,
                    )
                response = self.client.post(reverse('v1_auth_login'), {
                    'email': 'customer@example.com',
                    'password': 'wrong-password',
                }, format='json')
                self.assertEqual(
                    response.status_code, status.HTTP_429_TOO_MANY_REQUESTS,
                )
        finally:
            cache.clear()


class UnconfiguredSendTests(TestCase):
    """Medium: no HTTP attempt when Resend/Telegram are unconfigured,
    and ImageKit storage constructs without a private key."""

    @override_settings(RESEND_API_KEY=None, TELEGRAM_BOT_TOKEN=None,
                       TELEGRAM_CHAT_ID=None)
    def test_email_and_telegram_skip_http_when_unconfigured(self):
        from shop import emails
        with patch('shop.emails.requests.post') as mock_post:
            emails.send_resend_email('a@example.com', 's', 'b')
            emails.send_telegram('hello')
            self.assertEqual(
                emails.send_newsletter_campaign('s', 'b', []), 0,
            )
            mock_post.assert_not_called()
        with self.assertRaises(RuntimeError):
            emails.send_telegram('hello', raise_on_failure=True)

    @override_settings(IMAGEKIT_PRIVATE_KEY=None)
    def test_imagekit_storage_constructs_without_key(self):
        from shop.imagekit_storage import ImageKitStorage
        storage = ImageKitStorage()  # must not raise at construction/import
        self.assertEqual(storage.url('products/x.jpg'), 'products/x.jpg')
        with self.assertRaises(RuntimeError):
            storage._save('products/x.jpg', content=None)
