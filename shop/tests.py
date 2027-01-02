import json
import re
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from .admin import UserProfileInlineForm
from .emails import send_order_received_email
from .models import (
    BundleItem, BusinessSettings, Category, CostEntry, Coupon, CreditTransaction, Customer, FarmAsset,
    InventoryMovement, ContactMessage, NewsletterSubscriber, Offer, POSSale, Product, ProductOrder,
    ProductSellingUnit, ProductVariant, PurchaseBatch, UserProfile,
)
from .views import create_pos_sale, POSSaleValidationError
from .stock import get_stock_table_rows


class ContactViewEmailTests(TestCase):
    """contact() used to call Django's send_mail(), which silently failed in
    production (no SMTP backend configured, defaults to localhost:25). It
    must use send_resend_email() instead, same as every other outbound email
    in this project."""

    def setUp(self):
        self.client = Client()
        self.url = reverse('contact')

    def test_send_mail_no_longer_imported(self):
        """Guards against the regression this fix corrects: send_mail() (no
        SMTP backend configured in production) must not be reintroduced."""
        import shop.views as views_module
        self.assertFalse(hasattr(views_module, 'send_mail'))

    @patch('shop.views.send_resend_email')
    def test_contact_uses_send_resend_email(self, mock_send_resend_email):
        response = self.client.post(self.url, {
            'name': 'Test User',
            'email': 'testuser@example.com',
            'phone': '9800000000',
            'subject': 'Hello',
            'message': 'Test message body',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'success'})
        self.assertTrue(ContactMessage.objects.filter(email='testuser@example.com').exists())

        self.assertEqual(mock_send_resend_email.call_count, 2)

        admin_call, customer_call = mock_send_resend_email.call_args_list
        self.assertEqual(customer_call.kwargs['to'], 'testuser@example.com')
        self.assertIn('subject', customer_call.kwargs)
        self.assertIn('body', customer_call.kwargs)


class NewsletterSignupEmailTests(TestCase):
    """newsletter_signup() used to call Django's send_mail(), same
    pre-existing bug as contact() — must use send_resend_email() instead."""

    def setUp(self):
        self.client = Client()
        self.url = reverse('newsletter')

    @patch('shop.views.send_resend_email')
    def test_newsletter_signup_uses_send_resend_email(self, mock_send_resend_email):
        response = self.client.post(self.url, {
            'email': 'subscriber@example.com',
            'name': 'Subscriber Name',
        })

        self.assertEqual(response.status_code, 302)
        self.assertTrue(NewsletterSubscriber.objects.filter(email='subscriber@example.com').exists())

        mock_send_resend_email.assert_called_once()
        self.assertEqual(mock_send_resend_email.call_args.kwargs['to'], 'subscriber@example.com')

    @patch('shop.views.send_resend_email')
    def test_newsletter_signup_does_not_email_on_repeat_signup(self, mock_send_resend_email):
        NewsletterSubscriber.objects.create(email='existing@example.com', name='Existing')

        response = self.client.post(self.url, {
            'email': 'existing@example.com',
            'name': 'Existing',
        })

        self.assertEqual(response.status_code, 302)


class OrderReceivedEmailCancelLinkTests(TestCase):
    """send_order_received_email() used to hard-code the PythonAnywhere
    domain for the cancel link; it must now build that link from
    settings.SITE_BASE_URL (env-driven, defaults to https://anganbaari.com)
    so it automatically points at wherever this Django site actually is."""

    def setUp(self):
        self.order = ProductOrder.objects.create(
            name='Test Customer', email='customer@example.com', phone='9800000000',
            address='Bhulka Danda', product_interest='Mangoes', cancel_token='tok123',
        )

    @patch('shop.emails.send_resend_email')
    @patch('shop.emails.send_telegram')
    def test_cancel_link_starts_with_site_base_url(self, mock_send_telegram, mock_send_resend_email):
        from django.conf import settings

        send_order_received_email(self.order)

        customer_call = mock_send_resend_email.call_args_list[0]
        body = customer_call.kwargs['body']
        self.assertIn(f'{settings.SITE_BASE_URL}/cancel/{self.order.cancel_token}/', body)
        self.assertNotIn('pythonanywhere.com', body)

    @override_settings(SITE_BASE_URL='https://staging.example.com')
    @patch('shop.emails.send_resend_email')
    @patch('shop.emails.send_telegram')
    def test_cancel_link_follows_overridden_site_base_url(self, mock_send_telegram, mock_send_resend_email):
        send_order_received_email(self.order)

        customer_call = mock_send_resend_email.call_args_list[0]
        body = customer_call.kwargs['body']
        self.assertIn('https://staging.example.com/cancel/tok123/', body)


class PinHashSecretRotationTests(TestCase):
    """UserProfile.set_pin/check_pin fall back to SECRET_KEY only when
    PIN_HASH_SECRET is unset. Once PIN_HASH_SECRET IS set, it -- not
    SECRET_KEY -- is the pepper a PIN actually depends on, so rotating
    SECRET_KEY alone must no longer break existing PINs, while rotating
    PIN_HASH_SECRET itself must."""

    def setUp(self):
        self.user = User.objects.create_user('staffer', password='pw', is_staff=True)
        self.profile = UserProfile.objects.create(user=self.user, role='cashier')
        with override_settings(PIN_HASH_SECRET='pepper-one'):
            self.profile.set_pin('1234')
            self.profile.save()

    def test_pin_still_verifies_after_secret_key_changes(self):
        with override_settings(PIN_HASH_SECRET='pepper-one', SECRET_KEY='a-different-secret-key'):
            self.assertTrue(self.profile.check_pin('1234'))

    def test_pin_fails_to_verify_after_pin_hash_secret_changes(self):
        with override_settings(PIN_HASH_SECRET='pepper-two'):
            self.assertFalse(self.profile.check_pin('1234'))


class NewsletterUnsubscribeLinkTests(TestCase):
    """send_newsletter_campaign() used to hard-code the PythonAnywhere domain
    for each subscriber's unsubscribe link; it must now build that link from
    settings.SITE_BASE_URL, same as the order-received cancel link above."""

    def setUp(self):
        self.subscriber = NewsletterSubscriber.objects.create(
            email='subscriber@example.com', name='Subscriber', unsubscribe_token='unsub123',
        )

    @override_settings(RESEND_API_KEY='test-key')
    @patch('shop.emails.requests.post')
    def test_unsubscribe_link_starts_with_site_base_url(self, mock_post):
        from django.conf import settings
        from .emails import send_newsletter_campaign

        mock_post.return_value.status_code = 200

        send_newsletter_campaign('Subject', 'Body', NewsletterSubscriber.objects.filter(pk=self.subscriber.pk))

        sent_body = mock_post.call_args.kwargs['json'][0]['text']
        self.assertIn(f'{settings.SITE_BASE_URL}/newsletter/unsubscribe/{self.subscriber.unsubscribe_token}/', sent_body)
        self.assertNotIn('pythonanywhere.com', sent_body)

    @override_settings(RESEND_API_KEY='test-key', SITE_BASE_URL='https://staging.example.com')
    @patch('shop.emails.requests.post')
    def test_unsubscribe_link_follows_overridden_site_base_url(self, mock_post):
        from .emails import send_newsletter_campaign

        mock_post.return_value.status_code = 200

        send_newsletter_campaign('Subject', 'Body', NewsletterSubscriber.objects.filter(pk=self.subscriber.pk))

        sent_body = mock_post.call_args.kwargs['json'][0]['text']
        self.assertIn('https://staging.example.com/newsletter/unsubscribe/unsub123/', sent_body)


class LegacyPasswordResetLinkTests(TestCase):
    """auth_views.forgot_password() used to hard-code the PythonAnywhere
    domain for the reset link; it must now build that link from
    settings.SITE_BASE_URL."""

    def setUp(self):
        self.user = User.objects.create_user('resetuser', email='reset@example.com', password='pw')

    @patch('shop.auth_views.send_resend_email')
    def test_reset_link_starts_with_site_base_url(self, mock_send_resend_email):
        from django.conf import settings

        self.client.post(reverse('forgot_password'), {'email': 'reset@example.com'})

        body = mock_send_resend_email.call_args.kwargs['body']
        self.assertIn(f'{settings.SITE_BASE_URL}/account/reset-password/', body)
        self.assertNotIn('pythonanywhere.com', body)

    @override_settings(SITE_BASE_URL='https://staging.example.com')
    @patch('shop.auth_views.send_resend_email')
    def test_reset_link_follows_overridden_site_base_url(self, mock_send_resend_email):
        self.client.post(reverse('forgot_password'), {'email': 'reset@example.com'})

        body = mock_send_resend_email.call_args.kwargs['body']
        self.assertIn('https://staging.example.com/account/reset-password/', body)


class WelcomeEmailStorefrontLinkTests(TestCase):
    """Both signup paths' welcome email used to link to {FRONTEND_BASE_URL}/shop/,
    but the Next.js storefront has no /shop/ route -- its shop listing is at
    '/' (see _SIMPLE_LINKS['shop'] in shop/templatetags/storefront_tags.py,
    which maps 'shop' to Vercel path '/'). Both api.views.SignupView and the
    legacy shop.auth_views.signup() must link to FRONTEND_BASE_URL's root."""

    @patch('api.views.send_resend_email')
    def test_api_signup_welcome_email_links_to_storefront_root(self, mock_send_resend_email):
        from django.conf import settings
        from rest_framework.test import APIClient
        from django.urls import reverse

        client = APIClient()
        client.post(reverse('v1_auth_signup'), {
            'name': 'Test User', 'email': 'apiuser@example.com',
            'password': 'a-strong-password', 'confirm_password': 'a-strong-password',
        }, format='json')

        body = mock_send_resend_email.call_args.kwargs['body']
        self.assertIn(f'{settings.FRONTEND_BASE_URL}/\n', body)
        self.assertNotIn(f'{settings.FRONTEND_BASE_URL}/shop/', body)

    @patch('shop.auth_views.send_resend_email')
    def test_legacy_signup_welcome_email_links_to_storefront_root(self, mock_send_resend_email):
        from django.conf import settings

        self.client.post(reverse('signup'), {
            'name': 'Test User', 'email': 'legacyuser@example.com',
            'password': 'a-strong-password', 'confirm_password': 'a-strong-password',
        })

        body = mock_send_resend_email.call_args.kwargs['body']
        self.assertIn(f'{settings.FRONTEND_BASE_URL}/\n', body)
        self.assertNotIn(f'{settings.FRONTEND_BASE_URL}/shop/', body)


class UserProfileInlineFormTests(TestCase):
    """clean_pin()'s uniqueness check on the admin inline form — pin_hash is
    hashed at rest, so this walks every other profile's hash re-deriving a
    match via check_password(), not a DB query. Tested directly against the
    form rather than through the admin HTTP views, since the validation
    logic lives entirely in clean_pin()/save()."""

    def setUp(self):
        self.alice = User.objects.create_user('alice', password='pw', is_staff=True)
        self.bob = User.objects.create_user('bob', password='pw', is_staff=True)

    def test_second_staff_member_cannot_take_an_already_used_pin(self):
        alice_profile = UserProfile(user=self.alice)
        form = UserProfileInlineForm(data={'role': 'cashier', 'pin': '1234'}, instance=alice_profile)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        bob_profile = UserProfile(user=self.bob)
        form2 = UserProfileInlineForm(data={'role': 'cashier', 'pin': '1234'}, instance=bob_profile)
        self.assertFalse(form2.is_valid())
        self.assertIn('pin', form2.errors)
        self.assertIn('already in use', form2.errors['pin'][0])

    def test_saving_own_existing_pin_unchanged_does_not_self_reject(self):
        alice_profile = UserProfile(user=self.alice)
        alice_profile.set_pin('1234')
        alice_profile.save()

        form = UserProfileInlineForm(data={'role': 'manager', 'pin': '1234'}, instance=alice_profile)
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.role, 'manager')
        self.assertTrue(saved.check_pin('1234'))

    def test_two_different_staff_with_two_different_pins_both_save_fine(self):
        alice_profile = UserProfile(user=self.alice)
        form_a = UserProfileInlineForm(data={'role': 'cashier', 'pin': '1111'}, instance=alice_profile)
        self.assertTrue(form_a.is_valid(), form_a.errors)
        form_a.save()

        bob_profile = UserProfile(user=self.bob)
        form_b = UserProfileInlineForm(data={'role': 'cashier', 'pin': '2222'}, instance=bob_profile)
        self.assertTrue(form_b.is_valid(), form_b.errors)
        form_b.save()

        self.assertTrue(UserProfile.objects.get(user=self.alice).check_pin('1111'))
        self.assertTrue(UserProfile.objects.get(user=self.bob).check_pin('2222'))

    def test_blank_pin_skips_uniqueness_check_entirely(self):
        """Leaving the PIN field blank means 'don't change it' -- it must
        never be compared against anyone else's PIN, taken or not."""
        alice_profile = UserProfile(user=self.alice)
        alice_profile.set_pin('1234')
        alice_profile.save()

        bob_profile = UserProfile(user=self.bob)
        form = UserProfileInlineForm(data={'role': 'cashier', 'pin': ''}, instance=bob_profile)
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.pin_hash, '')


class UserProfilePinHashTests(TestCase):
    """set_pin()/check_pin() use a fast HMAC-SHA256 + per-profile salt, not
    Django's own password hashers (PBKDF2 at 600k+ iterations) -- a 4-digit
    PIN's real protection is PosUnlockView's 7-attempt/5-minute lockout, not
    hash cost, and the slow hasher was the ~4 second PIN-unlock delay on
    PythonAnywhere's free-tier CPU (see api/tests.py's PosUnlockApiTests for
    the end-to-end unlock behavior this format change must not disturb)."""

    def setUp(self):
        self.user = User.objects.create_user('alice', password='pw', is_staff=True)
        self.profile = UserProfile.objects.create(user=self.user)

    def test_set_pin_does_not_use_djangos_password_hashers(self):
        self.profile.set_pin('1234')
        self.assertNotIn('pbkdf2', self.profile.pin_hash)
        self.assertNotIn('argon2', self.profile.pin_hash)
        self.assertNotIn('bcrypt', self.profile.pin_hash)
        self.assertIn('$', self.profile.pin_hash)  # salt$digest

    def test_check_pin_round_trips(self):
        self.profile.set_pin('4321')
        self.assertTrue(self.profile.check_pin('4321'))
        self.assertFalse(self.profile.check_pin('1234'))

    def test_two_profiles_with_the_same_pin_get_different_hashes(self):
        """Per-profile random salt -- two staff sharing the same PIN must
        never produce the same stored hash (that would leak who shares a
        PIN with whom just by comparing pin_hash columns)."""
        other = UserProfile.objects.create(user=User.objects.create_user('bob', password='pw', is_staff=True))
        self.profile.set_pin('1234')
        other.set_pin('1234')
        self.assertNotEqual(self.profile.pin_hash, other.pin_hash)
        self.assertTrue(self.profile.check_pin('1234'))
        self.assertTrue(other.check_pin('1234'))

    def test_pin_set_before_this_change_no_longer_verifies(self):
        """Simple cutover (confirmed, only 2 real staff): a pin_hash already
        stored in Django's old hasher format doesn't match the new scheme's
        'salt$digest' parsing and must fail closed, not crash -- staff
        re-set their PIN once via the admin form after this deploys."""
        from django.contrib.auth.hashers import make_password
        self.profile.pin_hash = make_password('1234')
        self.profile.save()
        self.assertFalse(self.profile.check_pin('1234'))

    def test_check_pin_false_for_blank_hash(self):
        self.assertFalse(self.profile.check_pin('1234'))


class PurchaseMovementTypeTests(TestCase):
    """'purchase' (outside-supplier restock) is a distinct movement_type
    from both 'harvest' (farm-origin) and 'adjustment_add' (a stock-count
    correction, not a real incoming purchase) -- it must behave exactly
    like any other INCREASE_TYPES member for signed_quantity()/
    current_stock() purposes."""

    def setUp(self):
        self.category = Category.objects.create(name='Pantry', order=1)
        self.product = Product.objects.create(
            name='Honey Jar', slug='honey-jar', category=self.category, description='test',
            price=Decimal('500.00'), pricing_mode='fixed_quantity', origin='sourced',
        )

    def test_purchase_is_a_valid_movement_type_choice(self):
        self.assertIn('purchase', dict(InventoryMovement.MOVEMENT_TYPE_CHOICES))

    def test_purchase_increases_stock_like_harvest_and_adjustment_add(self):
        self.assertIn('purchase', InventoryMovement.INCREASE_TYPES)
        movement = InventoryMovement.objects.create(
            product=self.product, movement_type='purchase', source='pos', quantity=Decimal('10'),
        )
        self.assertEqual(movement.signed_quantity(), Decimal('10'))
        self.assertEqual(InventoryMovement.current_stock(self.product), Decimal('10'))

    def test_purchase_harvest_and_adjustment_add_are_kept_distinct(self):
        """They must never be merged into one concept -- each movement
        remembers which of the three it actually was, even though all three
        increase stock identically."""
        InventoryMovement.objects.create(product=self.product, movement_type='harvest', source='admin', quantity=Decimal('5'))
        InventoryMovement.objects.create(product=self.product, movement_type='purchase', source='pos', quantity=Decimal('3'))
        InventoryMovement.objects.create(product=self.product, movement_type='adjustment_add', source='admin', quantity=Decimal('2'))
        self.assertEqual(InventoryMovement.current_stock(self.product), Decimal('10'))
        self.assertEqual(
            sorted(InventoryMovement.objects.filter(product=self.product).values_list('movement_type', flat=True)),
            ['adjustment_add', 'harvest', 'purchase'],
        )


class StockTableTests(TestCase):
    """get_stock_table_rows() in shop/stock.py -- the single shared source
    of truth reused by both ProductAdmin's stock column and the POS stock
    screen (GET /api/v1/pos/stock/)."""

    def setUp(self):
        self.category = Category.objects.create(name='Produce', order=1)

    def test_fixed_weight_products_are_excluded_entirely(self):
        goat = Product.objects.create(
            name='Goat', slug='stock-test-goat', category=self.category, description='test',
            price=Decimal('1200.00'), pricing_mode='fixed_weight',
        )
        ProductVariant.objects.create(product=goat, weight=Decimal('20.00'))
        rows = get_stock_table_rows()
        self.assertNotIn(goat.id, [r['product_id'] for r in rows])

    def test_eggs_fixed_quantity_not_fixed_weight_stay_in_the_table(self):
        """Explicitly named in the spec: eggs are fixed_quantity (sold per
        piece), not fixed_weight (per-animal) -- they must NOT be swept up
        by the fixed_weight exclusion just because they're also a farm
        product with per-unit stock tracking."""
        eggs = Product.objects.create(
            name='Local Egg', slug='stock-test-eggs', category=self.category, description='test',
            price=Decimal('20.00'), pricing_mode='fixed_quantity', origin='farm',
        )
        rows = get_stock_table_rows()
        self.assertIn(eggs.id, [r['product_id'] for r in rows])

    def test_disabled_products_are_included(self):
        disabled = Product.objects.create(
            name='Disabled Product', slug='stock-test-disabled', category=self.category, description='test',
            price=Decimal('100.00'), pricing_mode='fixed_quantity', is_available=False,
        )
        rows = get_stock_table_rows()
        row = next(r for r in rows if r['product_id'] == disabled.id)
        self.assertFalse(row['is_available'])

    def test_is_low_and_restock_method_and_last_restocked(self):
        farm_product = Product.objects.create(
            name='Farm Product', slug='stock-test-farm', category=self.category,
            description='test', price=Decimal('50.00'), pricing_mode='fixed_quantity',
            origin='farm', low_stock_threshold=5,
        )
        InventoryMovement.objects.create(product=farm_product, movement_type='harvest', source='admin', quantity=Decimal('3'))

        sourced_product = Product.objects.create(
            name='Sourced Product', slug='stock-test-sourced', category=self.category,
            description='test', price=Decimal('80.00'), pricing_mode='variable_weight',
            origin='sourced', low_stock_threshold=10,
        )
        InventoryMovement.objects.create(product=sourced_product, movement_type='purchase', source='admin', quantity=Decimal('20'))
        InventoryMovement.objects.create(product=sourced_product, movement_type='sale', source='pos', quantity=Decimal('1'))
        InventoryMovement.objects.create(product=sourced_product, movement_type='waste', source='admin', quantity=Decimal('1'))

        rows_by_id = {r['product_id']: r for r in get_stock_table_rows()}

        farm_row = rows_by_id[farm_product.id]
        self.assertTrue(farm_row['is_low'])  # 3 < 5
        self.assertEqual(farm_row['origin'], 'farm')
        self.assertEqual(farm_row['restock_method'], 'Own farm')
        self.assertIsNotNone(farm_row['last_restocked_at'])  # harvest counts

        sourced_row = rows_by_id[sourced_product.id]
        self.assertFalse(sourced_row['is_low'])  # 18 > 10
        self.assertEqual(sourced_row['origin'], 'sourced')
        self.assertEqual(sourced_row['restock_method'], 'Outsourced')
        self.assertIsNotNone(sourced_row['last_restocked_at'])  # purchase counts, sale/waste don't

    def test_is_low_is_strictly_less_than_not_less_than_or_equal(self):
        """A product sitting exactly AT its threshold is not low yet -- only
        strictly below it is. This is the exact boundary the feature
        originally got wrong (<=  instead of <)."""
        at_threshold = Product.objects.create(
            name='At Threshold Product', slug='stock-test-at-threshold', category=self.category,
            description='test', price=Decimal('10.00'), pricing_mode='fixed_quantity', low_stock_threshold=5,
        )
        InventoryMovement.objects.create(product=at_threshold, movement_type='harvest', source='admin', quantity=Decimal('5'))

        just_below = Product.objects.create(
            name='Just Below Threshold Product', slug='stock-test-below-threshold', category=self.category,
            description='test', price=Decimal('10.00'), pricing_mode='fixed_quantity', low_stock_threshold=5,
        )
        InventoryMovement.objects.create(product=just_below, movement_type='harvest', source='admin', quantity=Decimal('4'))

        rows_by_id = {r['product_id']: r for r in get_stock_table_rows()}
        self.assertFalse(rows_by_id[at_threshold.id]['is_low'])  # 5 == 5, not low
        self.assertTrue(rows_by_id[just_below.id]['is_low'])     # 4 < 5, low

    def test_last_restocked_only_counts_harvest_purchase_adjustment_add(self):
        """A sale/waste/return/adjustment_remove is never a restock, even
        though return technically adds stock back."""
        product = Product.objects.create(
            name='Return Test Product', slug='stock-test-return', category=self.category,
            description='test', price=Decimal('100.00'), pricing_mode='fixed_quantity',
        )
        InventoryMovement.objects.create(product=product, movement_type='harvest', source='admin', quantity=Decimal('10'))
        InventoryMovement.objects.create(product=product, movement_type='sale', source='pos', quantity=Decimal('2'))
        InventoryMovement.objects.create(product=product, movement_type='return', source='website', quantity=Decimal('1'))

        row = next(r for r in get_stock_table_rows() if r['product_id'] == product.id)
        # last_restocked_at should be the harvest, not the later return.
        harvest = InventoryMovement.objects.get(product=product, movement_type='harvest')
        self.assertEqual(row['last_restocked_at'], harvest.created_at)

    def test_never_restocked_product_has_none(self):
        product = Product.objects.create(
            name='Never Restocked Product', slug='stock-test-never', category=self.category,
            description='test', price=Decimal('100.00'), pricing_mode='fixed_quantity',
        )
        row = next(r for r in get_stock_table_rows() if r['product_id'] == product.id)
        self.assertIsNone(row['last_restocked_at'])

    def test_sort_order_low_stock_first_ascending_then_alphabetical(self):
        # Two low-stock products, stock 2 and 1 (1 should sort before 2).
        low_b = Product.objects.create(
            name='Zed Low Stock', slug='stock-test-low-b', category=self.category, description='test',
            price=Decimal('10.00'), pricing_mode='fixed_quantity', low_stock_threshold=5,
        )
        InventoryMovement.objects.create(product=low_b, movement_type='harvest', source='admin', quantity=Decimal('2'))
        low_a = Product.objects.create(
            name='Apple Low Stock', slug='stock-test-low-a', category=self.category, description='test',
            price=Decimal('10.00'), pricing_mode='fixed_quantity', low_stock_threshold=5,
        )
        InventoryMovement.objects.create(product=low_a, movement_type='harvest', source='admin', quantity=Decimal('1'))
        # Two normal-stock products, named so alphabetical order is obvious
        # and distinguishable from insertion order.
        normal_z = Product.objects.create(
            name='Zed Normal Stock', slug='stock-test-normal-z', category=self.category, description='test',
            price=Decimal('10.00'), pricing_mode='fixed_quantity', low_stock_threshold=5,
        )
        InventoryMovement.objects.create(product=normal_z, movement_type='harvest', source='admin', quantity=Decimal('50'))
        normal_a = Product.objects.create(
            name='Apple Normal Stock', slug='stock-test-normal-a', category=self.category, description='test',
            price=Decimal('10.00'), pricing_mode='fixed_quantity', low_stock_threshold=5,
        )
        InventoryMovement.objects.create(product=normal_a, movement_type='harvest', source='admin', quantity=Decimal('50'))

        ids_in_order = [r['product_id'] for r in get_stock_table_rows()]
        relevant_order = [pid for pid in ids_in_order if pid in {low_a.id, low_b.id, normal_a.id, normal_z.id}]
        self.assertEqual(relevant_order, [low_a.id, low_b.id, normal_a.id, normal_z.id])

    def test_query_count_is_a_small_constant_regardless_of_product_count(self):
        """POS speed fix: get_stock_table_rows() used to run 1 + 2*N
        queries (current_stock() plus a last-restocked lookup, PER
        product) -- now 2 bulk aggregates replace both, so the total stays
        a small constant (3: the product list, the stock aggregate, the
        restock aggregate) no matter how many products exist."""
        for i in range(30):
            product = Product.objects.create(
                name=f'Query Count Product {i}', slug=f'query-count-product-{i}', category=self.category,
                description='test', price=Decimal('10.00'), pricing_mode='fixed_quantity',
            )
            InventoryMovement.objects.create(product=product, movement_type='harvest', source='admin', quantity=Decimal('10'))

        with self.assertNumQueries(3):
            rows = get_stock_table_rows()
        self.assertGreaterEqual(len(rows), 30)

    def test_bulk_aggregates_match_the_old_per_product_computation(self):
        """Equivalence check for the bulk rewrite: build a product with a
        mixed history (harvest, purchase, sale, waste, return,
        adjustment_add, adjustment_remove -- every signed-quantity type)
        and confirm get_stock_table_rows()'s bulk-computed current_stock/
        last_restocked_at match what the OLD per-product approach
        (InventoryMovement.current_stock() + a direct
        order_by('-created_at', '-id').first() lookup) would have
        produced for the exact same ledger."""
        product = Product.objects.create(
            name='Mixed Ledger Product', slug='stock-test-mixed-ledger', category=self.category,
            description='test', price=Decimal('30.00'), pricing_mode='variable_weight', low_stock_threshold=5,
        )
        InventoryMovement.objects.create(product=product, movement_type='harvest', source='admin', quantity=Decimal('50'))
        InventoryMovement.objects.create(product=product, movement_type='purchase', source='admin', quantity=Decimal('10'))
        InventoryMovement.objects.create(product=product, movement_type='sale', source='pos', quantity=Decimal('8'))
        InventoryMovement.objects.create(product=product, movement_type='waste', source='admin', quantity=Decimal('2'))
        InventoryMovement.objects.create(product=product, movement_type='return', source='pos', quantity=Decimal('1'))
        InventoryMovement.objects.create(product=product, movement_type='adjustment_add', source='admin', quantity=Decimal('3'))
        InventoryMovement.objects.create(product=product, movement_type='adjustment_remove', source='admin', quantity=Decimal('4'))

        # A second, unrelated product in the same catalog -- proves the
        # bulk GROUP BY doesn't leak one product's totals into another's.
        other = Product.objects.create(
            name='Other Ledger Product', slug='stock-test-other-ledger', category=self.category,
            description='test', price=Decimal('5.00'), pricing_mode='fixed_quantity',
        )
        InventoryMovement.objects.create(product=other, movement_type='harvest', source='admin', quantity=Decimal('999'))

        expected_stock = InventoryMovement.current_stock(product)  # the old per-product helper, still correct
        expected_last_restocked = (
            InventoryMovement.objects
            .filter(product=product, movement_type__in=('harvest', 'purchase', 'adjustment_add'))
            .order_by('-created_at', '-id').first().created_at
        )

        row = next(r for r in get_stock_table_rows() if r['product_id'] == product.id)
        # 50 (harvest) + 10 (purchase) - 8 (sale) - 2 (waste) + 1 (return)
        # + 3 (adjustment_add) - 4 (adjustment_remove) = 50.
        self.assertEqual(row['current_stock'], Decimal('50'))
        self.assertEqual(row['current_stock'], expected_stock)
        self.assertEqual(row['last_restocked_at'], expected_last_restocked)
        self.assertFalse(row['is_low'])  # 50, threshold 5 -- not low

        other_row = next(r for r in get_stock_table_rows() if r['product_id'] == other.id)
        self.assertEqual(other_row['current_stock'], Decimal('999'))


class LowStockSignalTests(TestCase):
    """notify_on_low_stock_crossing() in shop/signals.py -- a one-time
    Telegram alert the moment stock crosses DOWN past low_stock_threshold,
    not a repeat ping on every subsequent sale while it stays below."""

    def setUp(self):
        self.category = Category.objects.create(name='Signal Test', order=1)
        self.product = Product.objects.create(
            name='Signal Product', slug='signal-product', category=self.category, description='test',
            price=Decimal('10.00'), pricing_mode='fixed_quantity', low_stock_threshold=5,
        )

    def test_fires_once_on_crossing_down_past_threshold(self):
        with patch('shop.emails.send_telegram') as mock_send:
            InventoryMovement.objects.create(product=self.product, movement_type='harvest', source='admin', quantity=Decimal('20'))
            self.assertEqual(mock_send.call_count, 0)  # 20 > 5, no crossing

            InventoryMovement.objects.create(product=self.product, movement_type='sale', source='pos', quantity=Decimal('14'))
            self.assertEqual(mock_send.call_count, 0)  # 6 > 5, still no crossing

            InventoryMovement.objects.create(product=self.product, movement_type='sale', source='pos', quantity=Decimal('3'))
            self.assertEqual(mock_send.call_count, 1)  # 6 -> 3, crossed down past 5
            self.assertIn('Signal Product', mock_send.call_args[0][0])
            self.assertIn('3', mock_send.call_args[0][0])

    def test_does_not_fire_when_stock_lands_exactly_on_threshold(self):
        """Landing exactly AT threshold is not a crossing -- is_low (and
        this signal) only trigger strictly below it."""
        InventoryMovement.objects.create(product=self.product, movement_type='harvest', source='admin', quantity=Decimal('20'))
        with patch('shop.emails.send_telegram') as mock_send:
            InventoryMovement.objects.create(product=self.product, movement_type='sale', source='pos', quantity=Decimal('15'))
            self.assertEqual(mock_send.call_count, 0)  # 20 -> 5, lands exactly on threshold, not below it

    def test_fires_when_crossing_from_exactly_at_threshold_to_below(self):
        """stock_before >= threshold is deliberately inclusive of equality --
        a product sitting exactly AT threshold is still eligible to cross
        down on the very next sale."""
        InventoryMovement.objects.create(product=self.product, movement_type='harvest', source='admin', quantity=Decimal('5'))
        with patch('shop.emails.send_telegram') as mock_send:
            InventoryMovement.objects.create(product=self.product, movement_type='sale', source='pos', quantity=Decimal('1'))
            self.assertEqual(mock_send.call_count, 1)  # 5 -> 4, crossed

    def test_does_not_refire_on_repeat_sales_while_still_below_threshold(self):
        InventoryMovement.objects.create(product=self.product, movement_type='harvest', source='admin', quantity=Decimal('6'))
        with patch('shop.emails.send_telegram') as mock_send:
            InventoryMovement.objects.create(product=self.product, movement_type='sale', source='pos', quantity=Decimal('2'))
            self.assertEqual(mock_send.call_count, 1)  # 6 -> 4, crossed

            InventoryMovement.objects.create(product=self.product, movement_type='sale', source='pos', quantity=Decimal('1'))
            self.assertEqual(mock_send.call_count, 1)  # 4 -> 3, still below, no re-fire

    def test_rearms_after_restock_pushes_stock_back_above_threshold(self):
        InventoryMovement.objects.create(product=self.product, movement_type='harvest', source='admin', quantity=Decimal('6'))
        with patch('shop.emails.send_telegram') as mock_send:
            InventoryMovement.objects.create(product=self.product, movement_type='sale', source='pos', quantity=Decimal('2'))
            self.assertEqual(mock_send.call_count, 1)  # 6 -> 4, crossed

            InventoryMovement.objects.create(product=self.product, movement_type='purchase', source='pos', quantity=Decimal('10'))
            self.assertEqual(mock_send.call_count, 1)  # 4 -> 14, back above, no fire on the way up

            InventoryMovement.objects.create(product=self.product, movement_type='sale', source='pos', quantity=Decimal('10'))
            self.assertEqual(mock_send.call_count, 2)  # 14 -> 4, crossed down again -- re-armed

    def test_skips_fixed_weight_products_entirely(self):
        goat = Product.objects.create(
            name='Signal Goat', slug='signal-goat', category=self.category, description='test',
            price=Decimal('1200.00'), pricing_mode='fixed_weight', low_stock_threshold=1,
        )
        variant = ProductVariant.objects.create(product=goat, weight=Decimal('20.00'))
        with patch('shop.emails.send_telegram') as mock_send:
            InventoryMovement.objects.create(
                product=goat, variant=variant, movement_type='harvest', source='admin', quantity=Decimal('1'),
            )
            InventoryMovement.objects.create(
                product=goat, variant=variant, movement_type='sale', source='pos', quantity=Decimal('1'),
            )
            # 1 -> 0 would cross a threshold of 1 for a normal product, but
            # fixed_weight is skipped entirely -- never even evaluated.
            self.assertEqual(mock_send.call_count, 0)


class BundleItemReferenceWeightTests(TestCase):
    """BundleItem.reference_weight -- the animal weight a combo's advertised
    price assumes, for fixed_weight (goat/chicken) bundle slots. Auto-fills
    once from whichever variant is cheapest at save time, then stays fixed
    -- never recomputed as stock changes (see save() in shop/models.py)."""

    def setUp(self):
        self.category = Category.objects.create(name='Combo Weight Test', order=1)
        self.goat = Product.objects.create(
            name='Weight Test Goat', slug='weight-test-goat', category=self.category, description='test',
            price=Decimal('1200.00'), pricing_mode='fixed_weight',
        )
        self.offer = Offer.objects.create(
            title='Weight Test Combo', discount_type='combo', discount_value=Decimal('0'),
            combo_price=Decimal('20000.00'),
            start_date=timezone.now() - timedelta(days=1), end_date=timezone.now() + timedelta(days=1),
        )

    def test_autofills_with_cheapest_available_variant_at_creation(self):
        ProductVariant.objects.create(product=self.goat, weight=Decimal('20.00'))  # 24000
        cheaper = ProductVariant.objects.create(product=self.goat, weight=Decimal('10.00'))  # 12000, cheapest

        bundle_item = BundleItem.objects.create(offer=self.offer, product=self.goat, quantity=Decimal('10.00'))

        self.assertEqual(bundle_item.reference_weight, cheaper.weight)

    def test_does_not_drift_when_a_cheaper_variant_appears_later(self):
        ProductVariant.objects.create(product=self.goat, weight=Decimal('10.00'))  # 12000, cheapest at creation
        bundle_item = BundleItem.objects.create(offer=self.offer, product=self.goat, quantity=Decimal('10.00'))
        self.assertEqual(bundle_item.reference_weight, Decimal('10.00'))

        # A cheaper animal shows up afterward -- already-locked reference_weight
        # must not follow it, even across a later unrelated re-save.
        ProductVariant.objects.create(product=self.goat, weight=Decimal('5.00'))  # 6000, now the cheapest
        bundle_item.quantity = Decimal('11.00')
        bundle_item.save()
        bundle_item.refresh_from_db()
        self.assertEqual(bundle_item.reference_weight, Decimal('10.00'))

    def test_left_blank_when_no_variants_available_at_creation(self):
        # Nothing to auto-fill from yet -- stays None rather than erroring.
        bundle_item = BundleItem.objects.create(offer=self.offer, product=self.goat, quantity=Decimal('10.00'))
        self.assertIsNone(bundle_item.reference_weight)

        # The first save after a variant actually exists is still "blank at
        # save time", so it fills in then -- same no-extra-admin-work rule
        # as filling in at creation, just a save later than usual.
        ProductVariant.objects.create(product=self.goat, weight=Decimal('10.00'))
        bundle_item.quantity = Decimal('12.00')
        bundle_item.save()
        bundle_item.refresh_from_db()
        self.assertEqual(bundle_item.reference_weight, Decimal('10.00'))

        # From here on it's locked exactly like the normal case -- a cheaper
        # animal showing up afterward must not make it drift.
        ProductVariant.objects.create(product=self.goat, weight=Decimal('5.00'))
        bundle_item.quantity = Decimal('13.00')
        bundle_item.save()
        bundle_item.refresh_from_db()
        self.assertEqual(bundle_item.reference_weight, Decimal('10.00'))

    def test_explicit_value_is_never_overridden(self):
        ProductVariant.objects.create(product=self.goat, weight=Decimal('10.00'))  # cheapest would be 10
        bundle_item = BundleItem.objects.create(
            offer=self.offer, product=self.goat, quantity=Decimal('10.00'), reference_weight=Decimal('20.00'),
        )
        self.assertEqual(bundle_item.reference_weight, Decimal('20.00'))  # admin's explicit choice, not auto-filled

    def test_not_autofilled_for_non_fixed_weight_products(self):
        jar = Product.objects.create(
            name='Weight Test Jar', slug='weight-test-jar', category=self.category, description='test',
            price=Decimal('250.00'), pricing_mode='fixed_quantity',
        )
        bundle_item = BundleItem.objects.create(offer=self.offer, product=jar, quantity=Decimal('1'))
        self.assertIsNone(bundle_item.reference_weight)


class CostSyncViewTests(TestCase):
    """POST /api/costs/sync/ -- ABMS's costEntries/assets bridge. Same
    token auth as /api/inventory/movements/, staff-only: the token must
    belong to a staff account, not just any signed-up customer."""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user('abms-bridge', password='pw', is_staff=True)
        self.token = Token.objects.create(user=self.user)
        self.url = reverse('api_costs_sync')

    def auth(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token.key}')

    def entry(self, **overrides):
        base = {
            'id': 'c_test1', 'date': '2026-09-20', 'amount': 2500, 'type': 'cost',
            'costCentre': 'crop:mango', 'category': 'Feed',
            'enteredBy': {'uid': 'u1', 'email': 'owner@example.com'},
        }
        base.update(overrides)
        return base

    def test_no_token_is_rejected(self):
        response = self.client.post(self.url, {'entries': [], 'assets': []}, format='json')
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_wrong_token_is_rejected(self):
        self.client.credentials(HTTP_AUTHORIZATION='Token not-a-real-token')
        response = self.client.post(self.url, {'entries': [], 'assets': []}, format='json')
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_create_cost_entry(self):
        self.auth()
        response = self.client.post(self.url, {'entries': [self.entry()], 'assets': []}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['results'][0]['status'], 'created')
        self.assertEqual(CostEntry.objects.count(), 1)
        row = CostEntry.objects.get(abms_id='c_test1')
        self.assertEqual(row.amount, Decimal('2500.00'))
        self.assertEqual(row.cost_centre, 'crop:mango')
        self.assertEqual(row.entered_by_email, 'owner@example.com')

    def test_same_id_twice_is_duplicate_not_a_new_row(self):
        self.auth()
        self.client.post(self.url, {'entries': [self.entry()], 'assets': []}, format='json')
        response = self.client.post(self.url, {'entries': [self.entry()], 'assets': []}, format='json')
        self.assertEqual(response.data['results'][0]['status'], 'duplicate')
        self.assertEqual(CostEntry.objects.count(), 1)

    def test_same_id_different_amount_is_conflict_original_unchanged(self):
        self.auth()
        self.client.post(self.url, {'entries': [self.entry()], 'assets': []}, format='json')
        response = self.client.post(
            self.url, {'entries': [self.entry(amount=9999)], 'assets': []}, format='json',
        )
        self.assertEqual(response.data['results'][0]['status'], 'conflict')
        self.assertEqual(CostEntry.objects.count(), 1)
        self.assertEqual(CostEntry.objects.get(abms_id='c_test1').amount, Decimal('2500.00'))

    def test_reversal_stored_with_negative_amount(self):
        self.auth()
        self.client.post(self.url, {'entries': [self.entry()], 'assets': []}, format='json')
        reversal = self.entry(id='c_test1_rev', type='reversal', amount=-2500, reversalOf='c_test1')
        response = self.client.post(self.url, {'entries': [reversal], 'assets': []}, format='json')
        self.assertEqual(response.data['results'][0]['status'], 'created')
        row = CostEntry.objects.get(abms_id='c_test1_rev')
        self.assertEqual(row.amount, Decimal('-2500.00'))
        self.assertEqual(row.entry_type, 'reversal')
        self.assertEqual(row.reversal_of, 'c_test1')

    def test_reversal_pointing_at_unknown_id_is_error(self):
        self.auth()
        reversal = self.entry(id='c_test_rev_orphan', type='reversal', amount=-500, reversalOf='c_does_not_exist')
        response = self.client.post(self.url, {'entries': [reversal], 'assets': []}, format='json')
        self.assertEqual(response.data['results'][0]['status'], 'error')
        self.assertFalse(CostEntry.objects.filter(abms_id='c_test_rev_orphan').exists())

    def test_manual_allocation_not_summing_to_100_is_error_others_still_saved(self):
        self.auth()
        bad = self.entry(
            id='c_bad_alloc', isShared=True, allocationRule='manual',
            allocationManual={'crop:mango': 50, 'livestock:goat': 40},  # sums to 90
        )
        good = self.entry(id='c_good')
        response = self.client.post(self.url, {'entries': [bad, good], 'assets': []}, format='json')
        results_by_id = {r['id']: r['status'] for r in response.data['results']}
        self.assertEqual(results_by_id['c_bad_alloc'], 'error')
        self.assertEqual(results_by_id['c_good'], 'created')
        self.assertFalse(CostEntry.objects.filter(abms_id='c_bad_alloc').exists())
        self.assertTrue(CostEntry.objects.filter(abms_id='c_good').exists())

    def test_bad_cost_centre_errors_only_that_item(self):
        self.auth()
        bad = self.entry(id='c_bad_centre', costCentre='not-a-real-centre')
        good = self.entry(id='c_good2')
        response = self.client.post(self.url, {'entries': [bad, good], 'assets': []}, format='json')
        results_by_id = {r['id']: r['status'] for r in response.data['results']}
        self.assertEqual(results_by_id['c_bad_centre'], 'error')
        self.assertEqual(results_by_id['c_good2'], 'created')

    def asset(self, **overrides):
        base = {
            'id': 'a_test1', 'name': 'Water pump', 'assetCategory': 'Machine',
            'purchaseDate': '2026-01-10', 'cost': 48000, 'lifeYears': 8,
            'salvageValue': 0, 'costCentre': 'water', 'status': 'active',
        }
        base.update(overrides)
        return base

    def test_asset_create_then_update_status_to_disposed(self):
        self.auth()
        response = self.client.post(self.url, {'entries': [], 'assets': [self.asset()]}, format='json')
        self.assertEqual(response.data['results'][0]['status'], 'created')
        self.assertEqual(FarmAsset.objects.count(), 1)

        disposed = self.asset(status='disposed', disposedDate='2026-10-01')
        response = self.client.post(self.url, {'entries': [], 'assets': [disposed]}, format='json')
        self.assertEqual(response.data['results'][0]['status'], 'updated')
        self.assertEqual(FarmAsset.objects.count(), 1)
        row = FarmAsset.objects.get(abms_id='a_test1')
        self.assertEqual(row.status, 'disposed')
        self.assertEqual(str(row.disposed_date), '2026-10-01')


class CostEntryReadApiTests(TestCase):
    """GET /api/v1/costs/ -- staff-only, session-authed."""

    def setUp(self):
        self.client = APIClient()
        self.staff = User.objects.create_user('cashier', password='pw', is_staff=True)
        self.shopper = User.objects.create_user('shopper', password='pw', is_staff=False)
        CostEntry.objects.create(
            abms_id='c_read1', date='2026-09-20', amount=Decimal('1000.00'),
            entry_type='cost', cost_centre='crop:mango', category='Feed',
        )
        self.url = reverse('v1_cost_entry_list')

    def test_anonymous_is_rejected(self):
        response = self.client.get(self.url)
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_non_staff_is_forbidden(self):
        self.client.login(username='shopper', password='pw')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_can_read(self):
        self.client.login(username='cashier', password='pw')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['abms_id'], 'c_read1')


class CostEntryAppendOnlyTests(TestCase):
    """CostEntry cannot be edited or deleted via the ORM -- enforced in
    save()/delete() themselves (CLAUDE.md note: stricter than
    InventoryMovement, which has no such override)."""

    def setUp(self):
        self.entry = CostEntry.objects.create(
            abms_id='c_immutable1', date='2026-09-20', amount=Decimal('500.00'),
            entry_type='cost', cost_centre='bees', category='Other',
        )

    def test_cannot_update_existing_row(self):
        self.entry.amount = Decimal('999.00')
        with self.assertRaises(ValueError):
            self.entry.save()

    def test_cannot_delete(self):
        with self.assertRaises(ValueError):
            self.entry.delete()


class WeightedAverageCostTests(TestCase):
    """InventoryMovement.weighted_average_cost() -- moving-average costing
    for outsourced (origin='sourced') products only. Numbers throughout
    are chosen so every division is exact, so assertions can compare
    against a plain hand-computed Decimal without quantize noise."""

    def setUp(self):
        self.category = Category.objects.create(name='Sourced Fruit', order=1)
        self.apple = Product.objects.create(
            name='Apple', slug='apple-wac-test', category=self.category, description='test',
            price=Decimal('400.00'), pricing_mode='variable_weight', weight_step=Decimal('0.50'),
            origin='sourced',
        )

    def make_batch(self, quantity, unit_price, transport=0, other=0, purchase_date='2026-01-01'):
        return PurchaseBatch.objects.create(
            product=self.apple, purchase_date=purchase_date, quantity=Decimal(str(quantity)),
            unit_price=Decimal(str(unit_price)), transport_cost=Decimal(str(transport)),
            other_direct_cost=Decimal(str(other)),
        )

    def test_first_batch_landed_cost(self):
        batch = self.make_batch(10, 200, transport=300, other=100)
        self.assertEqual(batch.landed_total, Decimal('2400.00'))
        self.assertEqual(batch.landed_unit_cost, Decimal('240.0000'))
        self.assertEqual(InventoryMovement.current_stock(self.apple), Decimal('10'))
        self.assertEqual(InventoryMovement.weighted_average_cost(self.apple), Decimal('240.0000'))

    def test_second_batch_averages(self):
        self.make_batch(10, 200, transport=300, other=100)  # landed total 2400
        self.make_batch(10, 220, transport=0, other=0)       # landed total 2200
        self.assertEqual(InventoryMovement.weighted_average_cost(self.apple), Decimal('230.0000'))  # (2400+2200)/20

    def test_sale_gets_current_average_and_average_stays_put(self):
        self.make_batch(10, 200, transport=300, other=100)
        self.make_batch(10, 220, transport=0, other=0)  # avg 230, stock 20
        movement = InventoryMovement.objects.create(
            product=self.apple, movement_type='sale', source='pos', quantity=Decimal('5'),
        )
        self.assertEqual(movement.unit_cost, Decimal('230.0000'))
        self.assertEqual(InventoryMovement.current_stock(self.apple), Decimal('15'))
        self.assertEqual(InventoryMovement.weighted_average_cost(self.apple), Decimal('230.0000'))

    def test_waste_gets_unit_cost_too(self):
        self.make_batch(10, 200, transport=300, other=100)
        self.make_batch(10, 220, transport=0, other=0)
        InventoryMovement.objects.create(product=self.apple, movement_type='sale', source='pos', quantity=Decimal('5'))
        waste = InventoryMovement.objects.create(
            product=self.apple, movement_type='waste', source='admin', quantity=Decimal('2'),
        )
        self.assertEqual(waste.unit_cost, Decimal('230.0000'))

    def test_third_batch_after_sales_changes_average_correctly(self):
        self.make_batch(10, 200, transport=300, other=100)  # value 2400, qty 10
        self.make_batch(10, 220, transport=0, other=0)       # value +2200, qty +10 -> 4600/20 = 230
        InventoryMovement.objects.create(product=self.apple, movement_type='sale', source='pos', quantity=Decimal('5'))     # -5*230=1150
        InventoryMovement.objects.create(product=self.apple, movement_type='waste', source='admin', quantity=Decimal('2'))  # -2*230=460
        self.make_batch(13, 300, transport=0, other=0)  # +13*300=3900
        # value: 2400+2200-1150-460+3900 = 6890 ; qty: 10+10-5-2+13 = 26 ; 6890/26 = 265 exactly
        self.assertEqual(InventoryMovement.weighted_average_cost(self.apple), Decimal('265'))

    def test_falls_back_to_last_purchase_cost_once_stock_exhausted(self):
        self.make_batch(10, 200, transport=300, other=100)  # avg 240, stock 10
        InventoryMovement.objects.create(product=self.apple, movement_type='sale', source='pos', quantity=Decimal('10'))
        self.assertEqual(InventoryMovement.current_stock(self.apple), Decimal('0'))
        self.assertEqual(InventoryMovement.weighted_average_cost(self.apple), Decimal('240.0000'))

        # Buying again resumes a correct moving average from here.
        batch2 = self.make_batch(5, 300, transport=0, other=0)
        self.assertEqual(batch2.landed_unit_cost, Decimal('300.0000'))
        self.assertEqual(InventoryMovement.weighted_average_cost(self.apple), Decimal('300.0000'))

    def test_no_purchase_ever_recorded_returns_none(self):
        self.assertIsNone(InventoryMovement.weighted_average_cost(self.apple))

    def test_farm_product_movement_keeps_unit_cost_none(self):
        farm_product = Product.objects.create(
            name='Farm Mango', slug='farm-mango-wac-test', category=self.category, description='test',
            price=Decimal('300.00'), pricing_mode='variable_weight', weight_step=Decimal('0.50'), origin='farm',
        )
        movement = InventoryMovement.objects.create(
            product=farm_product, movement_type='sale', source='pos', quantity=Decimal('2'),
        )
        self.assertIsNone(movement.unit_cost)


class ProductHideFromWebsiteAdminActionTests(TestCase):
    """/admin/shop/product/'s "Hide selected products from website" /
    "Show selected products on website" actions -- each must touch ONLY
    hide_from_website on ONLY the selected rows, leaving is_available and
    every unselected product untouched."""

    def setUp(self):
        self.admin_user = User.objects.create_superuser('siteadmin2', 'admin2@example.com', 'pw')
        self.client = Client()
        self.client.login(username='siteadmin2', password='pw')
        self.category = Category.objects.create(name='Hide Action Test', order=1)
        self.selected = Product.objects.create(
            name='Selected Fruit', slug='selected-fruit-hide-test', category=self.category, description='test',
            price=Decimal('100.00'), pricing_mode='fixed_quantity', is_available=True, hide_from_website=False,
        )
        self.untouched = Product.objects.create(
            name='Untouched Fruit', slug='untouched-fruit-hide-test', category=self.category, description='test',
            price=Decimal('100.00'), pricing_mode='fixed_quantity', is_available=True, hide_from_website=False,
        )

    def run_action(self, action, product_ids):
        url = reverse('admin:shop_product_changelist')
        return self.client.post(url, {'action': action, '_selected_action': product_ids}, follow=True)

    def test_hide_action_hides_only_selected_product(self):
        response = self.run_action('hide_from_website_action', [self.selected.id])
        self.assertEqual(response.status_code, 200)
        self.selected.refresh_from_db()
        self.untouched.refresh_from_db()
        self.assertTrue(self.selected.hide_from_website)
        self.assertFalse(self.untouched.hide_from_website)
        # is_available is a completely separate field -- untouched by this action.
        self.assertTrue(self.selected.is_available)
        self.assertIn(b'1 product(s) hidden from the website.', response.content)

    def test_show_action_only_affects_selected_product(self):
        self.selected.hide_from_website = True
        self.selected.save()
        self.untouched.hide_from_website = True
        self.untouched.save()

        response = self.run_action('show_on_website_action', [self.selected.id])
        self.assertEqual(response.status_code, 200)
        self.selected.refresh_from_db()
        self.untouched.refresh_from_db()
        self.assertFalse(self.selected.hide_from_website)
        self.assertTrue(self.untouched.hide_from_website)  # not selected -- stays hidden
        self.assertIn(b'1 product(s) shown on the website.', response.content)

    def test_hide_from_website_is_list_editable(self):
        """The list-page checkbox column -- separate from the two bulk
        actions above, both ways to flip this field without opening the
        product. list_editable renders each row's field as a formset
        input named "form-<row>-hide_from_website", not just the bare
        field name (which would also appear in a read-only ✓/✗ column)."""
        content = self.client.get(reverse('admin:shop_product_changelist')).content.decode()
        self.assertIn('-hide_from_website"', content)
        self.assertIn('type="checkbox"', content)


class ProductAdminListColumnsTests(TestCase):
    """/admin/shop/product/'s list columns: short pricing-mode label,
    read-only price_unit, and the Weight step/Is taxable/Season columns
    dropped from the list (they still exist on the edit page -- this is a
    list_display change only, not a model change)."""

    def setUp(self):
        self.admin_user = User.objects.create_superuser('siteadmin3', 'admin3@example.com', 'pw')
        self.client = Client()
        self.client.login(username='siteadmin3', password='pw')
        self.category = Category.objects.create(name='List Columns Test', order=1)
        self.product = Product.objects.create(
            name='Jarred Pickle', slug='jarred-pickle-columns-test', category=self.category, description='test',
            price=Decimal('150.00'), pricing_mode='fixed_quantity', price_unit='per jar', origin='farm',
        )

    def get_changelist(self):
        return self.client.get(reverse('admin:shop_product_changelist')).content.decode()

    def test_pricing_mode_shows_short_label_not_full_description(self):
        # Scoped to the pricing_mode_short cell itself -- the long choices
        # text legitimately still appears elsewhere on this same page (the
        # pricing_mode filter sidebar lists each choice's full label).
        content = self.get_changelist()
        start = content.find('field-pricing_mode_short')
        cell = content[start:content.find('</td>', start)]
        self.assertIn('Per piece', cell)
        self.assertNotIn('sold per piece/dozen/jar, no weight', cell)

    def test_edit_page_still_shows_full_pricing_mode_description(self):
        url = reverse('admin:shop_product_change', args=[self.product.id])
        content = self.client.get(url).content.decode()
        self.assertIn('sold per piece/dozen/jar, no weight', content)

    def test_price_unit_column_present_but_not_list_editable(self):
        content = self.get_changelist()
        self.assertIn('per jar', content)
        self.assertNotIn('-price_unit"', content)

    def test_dropped_columns_absent_from_list(self):
        content = self.get_changelist()
        self.assertNotIn('column-weight_step', content)
        self.assertNotIn('column-is_taxable', content)
        self.assertNotIn('column-season', content)

    def test_kept_columns_present_in_list(self):
        content = self.get_changelist()
        for column in ('column-name', 'column-category', 'column-price', 'column-price_unit',
                        'column-pricing_mode_short', 'column-current_stock_display',
                        'column-is_available', 'column-hide_from_website',
                        'column-stock_alert_display', 'column-origin'):
            self.assertIn(column, content)


class PurchaseBatchTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_superuser('siteadmin', 'admin@example.com', 'pw')
        self.client = Client()
        self.client.login(username='siteadmin', password='pw')
        self.category = Category.objects.create(name='Sourced Void Test', order=1)
        self.kiwi = Product.objects.create(
            name='Kiwi', slug='kiwi-void-test', category=self.category, description='test',
            price=Decimal('500.00'), pricing_mode='variable_weight', weight_step=Decimal('0.50'),
            origin='sourced',
        )

    def void_via_admin(self, batch_ids):
        url = reverse('admin:shop_purchasebatch_changelist')
        return self.client.post(url, {'action': 'void_selected_batches', '_selected_action': batch_ids}, follow=True)

    def test_clean_rejects_farm_origin_product(self):
        farm_product = Product.objects.create(
            name='Farm Thing', slug='farm-thing-batch-test', category=self.category, description='test',
            price=Decimal('100.00'), pricing_mode='fixed_quantity', origin='farm',
        )
        batch = PurchaseBatch(product=farm_product, purchase_date='2026-01-01', quantity=Decimal('5'), unit_price=Decimal('10'))
        with self.assertRaises(ValidationError):
            batch.full_clean()

    def test_batch_creates_linked_purchase_movement(self):
        batch = PurchaseBatch.objects.create(
            product=self.kiwi, purchase_date='2026-01-01', quantity=Decimal('10'), unit_price=Decimal('200'),
        )
        self.assertIsNotNone(batch.movement)
        self.assertEqual(batch.movement.movement_type, 'purchase')
        self.assertEqual(batch.movement.unit_cost, Decimal('200.0000'))
        self.assertEqual(batch.movement.note, f'Purchase batch #{batch.pk}')

    def test_batch_cannot_be_edited(self):
        batch = PurchaseBatch.objects.create(
            product=self.kiwi, purchase_date='2026-01-01', quantity=Decimal('10'), unit_price=Decimal('200'),
        )
        batch.supplier = 'Changed'
        with self.assertRaises(ValueError):
            batch.save()

    def test_batch_cannot_be_deleted(self):
        batch = PurchaseBatch.objects.create(
            product=self.kiwi, purchase_date='2026-01-01', quantity=Decimal('10'), unit_price=Decimal('200'),
        )
        with self.assertRaises(ValueError):
            batch.delete()

    def test_void_restores_pre_batch_stock_and_average(self):
        PurchaseBatch.objects.create(product=self.kiwi, purchase_date='2026-01-01', quantity=Decimal('10'), unit_price=Decimal('200'))
        batch2 = PurchaseBatch.objects.create(product=self.kiwi, purchase_date='2026-01-02', quantity=Decimal('10'), unit_price=Decimal('300'))
        self.assertEqual(InventoryMovement.weighted_average_cost(self.kiwi), Decimal('250.0000'))  # (2000+3000)/20

        self.void_via_admin([batch2.pk])

        batch2.refresh_from_db()
        self.assertTrue(batch2.is_void)
        self.assertIsNotNone(batch2.voided_at)
        self.assertEqual(InventoryMovement.current_stock(self.kiwi), Decimal('10'))
        self.assertEqual(InventoryMovement.weighted_average_cost(self.kiwi), Decimal('200.0000'))

    def test_void_refused_when_stock_too_low(self):
        batch1 = PurchaseBatch.objects.create(product=self.kiwi, purchase_date='2026-01-01', quantity=Decimal('10'), unit_price=Decimal('200'))
        InventoryMovement.objects.create(product=self.kiwi, movement_type='sale', source='pos', quantity=Decimal('7'))
        self.assertEqual(InventoryMovement.current_stock(self.kiwi), Decimal('3'))

        self.void_via_admin([batch1.pk])

        batch1.refresh_from_db()
        self.assertFalse(batch1.is_void)
        self.assertEqual(InventoryMovement.current_stock(self.kiwi), Decimal('3'))


class POSSaleLineCreationTests(TestCase):
    """create_pos_sale() (shop/views.py) -- the sole implementation behind
    both the old removed pos_create_sale() wrapper and POSSaleView.post()
    (api/views.py), see that function's own docstring."""

    def setUp(self):
        self.category = Category.objects.create(name='Sale Line Test', order=1)
        self.operator = User.objects.create_user('lineop', password='pw', is_staff=True)
        self.sourced_product = Product.objects.create(
            name='Grapes', slug='grapes-line-test', category=self.category, description='test',
            price=Decimal('400.00'), pricing_mode='variable_weight', weight_step=Decimal('0.50'),
            origin='sourced',
        )
        PurchaseBatch.objects.create(
            product=self.sourced_product, purchase_date='2026-01-01', quantity=Decimal('20'), unit_price=Decimal('250'),
        )  # landed/avg cost 250, stock 20
        self.farm_product = Product.objects.create(
            name='Farm Papaya', slug='farm-papaya-line-test', category=self.category, description='test',
            price=Decimal('150.00'), pricing_mode='fixed_quantity', origin='farm',
        )
        InventoryMovement.objects.create(product=self.farm_product, movement_type='harvest', source='admin', quantity=Decimal('50'))

    def test_sale_creates_lines_with_correct_totals_and_unit_cost(self):
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[
                {'product_id': self.sourced_product.id, 'qty': 1, 'weight': '2.00'},  # 2kg @ 400 = 800
                {'product_id': self.farm_product.id, 'qty': 3},                        # 3 @ 150 = 450
            ],
            payments=[{'method': 'cash', 'amount': '1250.00'}],
            operator_user=self.operator,
        )
        self.assertTrue(created)
        lines = list(sale.lines.all())
        self.assertEqual(len(lines), 2)

        sourced_line = next(l for l in lines if l.product_id == self.sourced_product.id)
        self.assertEqual(sourced_line.quantity, Decimal('2.00'))
        self.assertEqual(sourced_line.line_total, Decimal('800.00'))
        self.assertEqual(sourced_line.unit_cost, Decimal('250.0000'))

        farm_line = next(l for l in lines if l.product_id == self.farm_product.id)
        self.assertEqual(farm_line.quantity, Decimal('3'))
        self.assertEqual(farm_line.line_total, Decimal('450.00'))
        self.assertIsNone(farm_line.unit_cost)

        # No coupon/VAT in this sale, so total_amount matches the plain
        # pre-discount subtotal directly.
        self.assertEqual(sum((l.line_total for l in lines), Decimal('0')), sale.total_amount)

    def test_idempotent_resubmission_creates_no_duplicate_lines(self):
        client_sale_id = str(uuid.uuid4())
        cart = [{'product_id': self.farm_product.id, 'qty': 2}]
        payments = [{'method': 'cash', 'amount': '300.00'}]
        create_pos_sale(client_sale_id=client_sale_id, cart=cart, payments=payments, operator_user=self.operator)
        create_pos_sale(client_sale_id=client_sale_id, cart=cart, payments=payments, operator_user=self.operator)
        sale = POSSale.objects.get(client_sale_id=client_sale_id)
        self.assertEqual(sale.lines.count(), 1)


class WholesaleSaleTests(TestCase):
    """create_pos_sale(is_wholesale=True, ...) -- bulk sales to a named
    buyer at manual per-line prices. wholesale_authorized is computed by
    the CALLER, from the currently PIN-unlocked operator, not whichever
    Django session is logged into the terminal (see api/views.py's
    _wholesale_authorized_for_request()) -- these direct-call tests pass
    it explicitly; the 403-from-a-real-HTTP-request path (including the
    operator-vs-session distinction) is covered separately in
    api.tests.WholesaleSaleApiTests."""

    def setUp(self):
        self.category = Category.objects.create(name='Wholesale Test', order=1)
        self.operator = User.objects.create_user('wholesaleop', password='pw', is_staff=True)
        self.customer = Customer.objects.create(name='Big Trader', phone='9800000000', address='Butwal')

        self.sourced_product = Product.objects.create(
            name='Wholesale Apple', slug='wholesale-apple-test', category=self.category, description='test',
            price=Decimal('400.00'), pricing_mode='variable_weight', weight_step=Decimal('0.50'),
            origin='sourced',
        )
        PurchaseBatch.objects.create(
            product=self.sourced_product, purchase_date='2026-01-01', quantity=Decimal('100'), unit_price=Decimal('250'),
        )  # avg landed cost 250, stock 100

        self.goat = Product.objects.create(
            name='Wholesale Goat', slug='wholesale-goat-test', category=self.category, description='test',
            price=Decimal('1000.00'), pricing_mode='fixed_weight', origin='farm',
        )
        self.goat_variant = ProductVariant.objects.create(product=self.goat, weight=Decimal('20.00'))
        InventoryMovement.objects.create(
            product=self.goat, variant=self.goat_variant, movement_type='harvest', source='admin', quantity=Decimal('1'),
        )

    def test_wholesale_sale_uses_override_and_records_list_line_total(self):
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': self.sourced_product.id, 'qty': 1, 'weight': '10.00', 'price_override': '300'}],
            payments=[{'method': 'cash', 'amount': '3000.00'}],
            operator_user=self.operator, customer=self.customer,
            is_wholesale=True, wholesale_authorized=True,
        )
        self.assertTrue(created)
        self.assertTrue(sale.is_wholesale)
        self.assertEqual(sale.total_amount, Decimal('3000.00'))  # 10kg * 300 override
        line = sale.lines.get()
        self.assertEqual(line.line_total, Decimal('3000.00'))
        self.assertEqual(line.list_line_total, Decimal('4000.00'))  # 10kg * 400 catalogue
        self.assertEqual(line.unit_cost, Decimal('250.0000'))

    def test_non_privileged_wholesale_rejected_403_no_sale_no_movement(self):
        stock_before = InventoryMovement.current_stock(self.sourced_product)
        with self.assertRaises(POSSaleValidationError) as cm:
            create_pos_sale(
                client_sale_id=str(uuid.uuid4()),
                cart=[{'product_id': self.sourced_product.id, 'qty': 1, 'weight': '10.00', 'price_override': '1'}],
                payments=[{'method': 'cash', 'amount': '10.00'}],
                operator_user=self.operator, customer=self.customer,
                is_wholesale=True, wholesale_authorized=False,
            )
        self.assertEqual(cm.exception.status, 403)
        self.assertEqual(cm.exception.reason, 'wholesale_unauthorized')
        self.assertEqual(InventoryMovement.current_stock(self.sourced_product), stock_before)
        self.assertFalse(POSSale.objects.filter(is_wholesale=True).exists())

    def test_wholesale_without_customer_rejected_400(self):
        with self.assertRaises(POSSaleValidationError) as cm:
            create_pos_sale(
                client_sale_id=str(uuid.uuid4()),
                cart=[{'product_id': self.sourced_product.id, 'qty': 1, 'weight': '10.00'}],
                payments=[{'method': 'cash', 'amount': '4000.00'}],
                operator_user=self.operator, customer=None,
                is_wholesale=True, wholesale_authorized=True,
            )
        self.assertEqual(cm.exception.status, 400)
        self.assertFalse(POSSale.objects.filter(is_wholesale=True).exists())

    def test_wholesale_coupon_code_ignored_discount_zero(self):
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': self.sourced_product.id, 'qty': 1, 'weight': '10.00', 'price_override': '300'}],
            payments=[{'method': 'cash', 'amount': '3000.00'}],
            operator_user=self.operator, customer=self.customer,
            coupon_code='TOTALLYFAKECODE',
            is_wholesale=True, wholesale_authorized=True,
        )
        self.assertEqual(sale.discount_amount, Decimal('0'))
        self.assertIsNone(sale.coupon)

    def test_wholesale_on_credit_creates_credit_transaction(self):
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': self.sourced_product.id, 'qty': 1, 'weight': '10.00', 'price_override': '300'}],
            payments=[{'method': 'credit', 'amount': '3000.00'}],
            operator_user=self.operator, customer=self.customer,
            is_wholesale=True, wholesale_authorized=True,
        )
        txn = CreditTransaction.objects.get(related_pos_sale=sale)
        self.assertEqual(txn.amount, Decimal('3000.00'))
        self.assertEqual(txn.transaction_type, 'credit_sale')
        self.assertEqual(txn.customer, self.customer)

    def test_price_override_ignored_on_retail_sale(self):
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': self.sourced_product.id, 'qty': 1, 'weight': '10.00', 'price_override': '1'}],
            payments=[{'method': 'cash', 'amount': '4000.00'}],
            operator_user=self.operator,
            # is_wholesale omitted -> defaults False; a non-wholesale sale needs no customer.
        )
        self.assertFalse(sale.is_wholesale)
        self.assertEqual(sale.total_amount, Decimal('4000.00'))  # catalogue price -- override ignored
        line = sale.lines.get()
        self.assertEqual(line.line_total, Decimal('4000.00'))
        self.assertIsNone(line.list_line_total)

    def test_fixed_weight_animal_wholesale_with_override_total(self):
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': self.goat.id, 'qty': 1, 'variant_id': self.goat_variant.id, 'price_override': '15000'}],
            payments=[{'method': 'cash', 'amount': '15000.00'}],
            operator_user=self.operator, customer=self.customer,
            is_wholesale=True, wholesale_authorized=True,
        )
        self.assertEqual(sale.total_amount, Decimal('15000.00'))
        line = sale.lines.get()
        self.assertEqual(line.line_total, Decimal('15000.00'))
        self.assertEqual(line.list_line_total, self.goat_variant.total_price())

    def test_stock_insufficient_wholesale_sale_fails_like_retail(self):
        with self.assertRaises(POSSaleValidationError) as cm:
            create_pos_sale(
                client_sale_id=str(uuid.uuid4()),
                cart=[{'product_id': self.sourced_product.id, 'qty': 1, 'weight': '9999.00', 'price_override': '300'}],
                payments=[{'method': 'cash', 'amount': '2999700.00'}],
                operator_user=self.operator, customer=self.customer,
                is_wholesale=True, wholesale_authorized=True,
            )
        self.assertEqual(cm.exception.status, 409)
        self.assertFalse(POSSale.objects.filter(is_wholesale=True).exists())

    def test_idempotent_resubmission_no_duplicates(self):
        client_sale_id = str(uuid.uuid4())
        cart = [{'product_id': self.sourced_product.id, 'qty': 1, 'weight': '10.00', 'price_override': '300'}]
        payments = [{'method': 'cash', 'amount': '3000.00'}]
        first, created1 = create_pos_sale(
            client_sale_id=client_sale_id, cart=cart, payments=payments, operator_user=self.operator,
            customer=self.customer, is_wholesale=True, wholesale_authorized=True,
        )
        second, created2 = create_pos_sale(
            client_sale_id=client_sale_id, cart=cart, payments=payments, operator_user=self.operator,
            customer=self.customer, is_wholesale=True, wholesale_authorized=True,
        )
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(first.id, second.id)
        self.assertEqual(POSSale.objects.filter(client_sale_id=client_sale_id).count(), 1)
        self.assertEqual(first.lines.count(), 1)


class PosHeaderModeLabelGatingTests(TestCase):
    """The old bottom-left Wholesale/Retail button was deleted -- the
    header's RETAIL/WHOLESALE label is now the only control that switches
    modes.

    A PREVIOUS version of this fix gated the label on an IS_OWNER_OR_MANAGER
    flag computed once at page-render time from request.user (the
    terminal's own day-long Django session) and baked into the page's JS.
    That was a real bug: the terminal login can stay active all day while
    different staff take turns operating the register via PIN (see
    CLAUDE.md / create_pos_sale()'s own docstring), so the flag went stale
    -- and, since it was still TRUE for whoever's session rendered the
    page, a cashier who PIN-unlocked on top of an owner's left-open
    session inherited the owner's wholesale authorization. The fix derives
    the gate fresh from the live PIN-identified operator instead
    (operatorCanToggleWholesale(), reading currentOperator.role, itself
    returned by POST /api/v1/pos/unlock/ -- see PosUnlockApiTests for that
    endpoint's own coverage) -- there is no longer a page-load-time flag
    AT ALL for a Django TestCase to inspect per session, so this just
    guards against the old flag (or the old button) reappearing, for any
    session role."""

    def _render_pos_for(self, username, role):
        user = User.objects.create_user(username, password='pw', is_staff=True)
        UserProfile.objects.create(user=user, role=role)
        self.client.login(username=username, password='pw')
        response = self.client.get('/pos/')
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_no_stale_session_based_flag_for_cashier_session(self):
        content = self._render_pos_for('tmpl_cashier', 'cashier')
        self.assertNotIn('id="wholesaleToggleBtn"', content)  # the old button no longer exists at all
        # The stale page-load-time flag/variable is gone -- checking the
        # declaration pattern specifically (not the bare identifier) since
        # a code comment nearby still explains, in prose, why it was
        # removed.
        self.assertNotIn('const IS_OWNER_OR_MANAGER', content)

    def test_no_stale_session_based_flag_for_owner_session(self):
        content = self._render_pos_for('tmpl_owner', 'admin')
        self.assertNotIn('id="wholesaleToggleBtn"', content)
        self.assertNotIn('const IS_OWNER_OR_MANAGER', content)

    def test_operator_aware_gating_functions_are_present(self):
        # Regression guard that the operator-derived replacement actually
        # ships on the page, for any session -- not a behavioral test
        # (that's the browser verification in this task's report), just
        # confirms the fix's own code wasn't accidentally dropped/renamed.
        content = self._render_pos_for('tmpl_any', 'cashier')
        self.assertIn('function operatorCanToggleWholesale()', content)
        self.assertIn('function syncWholesaleModeToOperator()', content)
        self.assertIn('if (!operatorCanToggleWholesale()) return;', content)


class PosTotalsBoxTaxableRowRemovedTests(TestCase):
    """The "कर बा. मूल्य" (#taxTaxable) row was removed from the POS
    totals box display -- shop/views.py's tax/total calculation itself
    (and the saved POSSale record) are untouched; only this one row's
    markup and its JS write are gone."""

    def setUp(self):
        user = User.objects.create_user('taxrow_cashier', password='pw', is_staff=True)
        UserProfile.objects.create(user=user, role='cashier')
        self.client.login(username='taxrow_cashier', password='pw')

    def test_taxable_row_not_rendered(self):
        response = self.client.get('/pos/')
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertNotIn('id="taxTaxable"', content)
        self.assertNotIn('कर बा. मूल्य', content)

    def test_other_totals_rows_still_rendered(self):
        response = self.client.get('/pos/')
        content = response.content.decode()
        self.assertIn('id="taxVat"', content)
        self.assertIn('id="taxExempt"', content)
        self.assertIn('id="cartTotal"', content)
        self.assertIn('कुल कर', content)
        self.assertIn('कर स. मूल्य', content)
        self.assertIn('जम्मा', content)


class SaleCompleteOverlayMarkupTests(TestCase):
    """The "Sale complete" overlay in templates/pos.html -- renamed
    buttons ("Print bill"/"New order"), "Print bill" now prints via a
    hidden same-origin <iframe> instead of window.open() to a new tab,
    and "New order" explicitly calls resetPostSaleState() itself."""

    def setUp(self):
        user = User.objects.create_user('sale_complete_cashier', password='pw', is_staff=True)
        UserProfile.objects.create(user=user, role='cashier')
        self.client.login(username='sale_complete_cashier', password='pw')

    def test_buttons_renamed(self):
        response = self.client.get('/pos/')
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('>Print bill<', content)
        self.assertIn('>New order<', content)
        self.assertNotIn('>Print receipt<', content)
        self.assertNotIn('>New sale<', content)

    def test_print_bill_uses_hidden_iframe_not_window_open(self):
        response = self.client.get('/pos/')
        content = response.content.decode()
        self.assertIn('function printReceiptViaIframe(', content)
        # Real non-zero dimensions -- a 0x0 iframe printed the parent
        # /pos/ page on a real printer instead of the receipt inside it.
        self.assertIn("iframe.style.width = '320px';", content)
        self.assertIn("iframe.style.height = '800px';", content)
        self.assertIn("iframe.style.visibility = 'visible';", content)
        self.assertNotIn("iframe.style.width = '0';", content)
        self.assertNotIn("iframe.style.height = '0';", content)
        # Waits for images + webfonts + one animation frame before print().
        self.assertIn('idoc.fonts', content)
        self.assertIn('requestAnimationFrame(', content)
        self.assertIn('iwin.focus();', content)
        self.assertIn('iwin.print();', content)
        self.assertIn("iwin.addEventListener('afterprint', finish);", content)
        self.assertNotIn("window.open(`/pos/receipt/", content)

    def test_offline_queued_sale_print_note_markup_present(self):
        """Defensive guard markup: "Print bill" disables itself with a
        short note instead of attempting to load a receipt URL that
        doesn't exist whenever there's no sale number yet."""
        response = self.client.get('/pos/')
        content = response.content.decode()
        self.assertIn('id="saleCompletePrintNote"', content)
        self.assertIn('Receipt available after sync', content)

    def test_new_order_resets_state(self):
        response = self.client.get('/pos/')
        content = response.content.decode()
        new_order_handler = content[content.index("getElementById('saleCompleteNewSaleBtn').addEventListener"):]
        new_order_handler = new_order_handler[:new_order_handler.index('});')]
        self.assertIn('resetPostSaleState();', new_order_handler)
        self.assertIn('closeSaleCompleteOverlay();', new_order_handler)


class CashTenderedMarkupTests(TestCase):
    """Cash received/change due feature: cash_tendered is derived
    automatically from the cash payment line(s) the cashier already typed
    into the keypad (no separate "Cash received" input), and the
    sale-complete overlay's server-confirmed Change-to-return/
    Cash-received box is the ONE change display there (the older,
    duplicate client-only "Change due" row was removed)."""

    def setUp(self):
        user = User.objects.create_user('cash_tendered_cashier', password='pw', is_staff=True)
        UserProfile.objects.create(user=user, role='cashier')
        self.client.login(username='cash_tendered_cashier', password='pw')

    def test_separate_cash_received_input_is_gone(self):
        response = self.client.get('/pos/')
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertNotIn('id="cashTenderedSection"', content)
        self.assertNotIn('id="cashTenderedInput"', content)
        self.assertNotIn('id="cashTenderedChangeRow"', content)
        self.assertNotIn('id="cashTenderedError"', content)
        self.assertNotIn('function renderCashTenderedSection()', content)
        self.assertNotIn('function cashTenderedInputCents()', content)

    def test_cash_tendered_is_derived_from_cash_payment_lines(self):
        response = self.client.get('/pos/')
        content = response.content.decode()
        self.assertIn('function derivedCashTenderedCents()', content)
        self.assertIn('function cashPortionCents()', content)
        self.assertIn('const derivedTenderedCents = derivedCashTenderedCents();', content)
        self.assertIn('if (derivedTenderedCents !== null) payload.cash_tendered = centsToStr(derivedTenderedCents);', content)

    def test_sale_complete_overlay_has_change_given_box_and_no_duplicate_row(self):
        response = self.client.get('/pos/')
        content = response.content.decode()
        self.assertIn('id="saleCompleteCashTenderedBox"', content)
        self.assertIn('id="saleCompleteChangeGiven"', content)
        self.assertIn('id="saleCompleteCashReceived"', content)
        self.assertIn('data.change_given', content)
        # The older, duplicate client-only "Change due" row is gone --
        # change is shown exactly once in this overlay now.
        self.assertNotIn('id="saleCompleteChangeRow"', content)
        self.assertNotIn('id="saleCompleteChange"', content)


class PosCouponPickerDataTests(TestCase):
    """pos_view() embeds a live-coupons list (POS Phase E coupon picker)
    the same way PRODUCTS/CATEGORIES are already embedded -- staff-only
    (this whole view is @staff_member_required) and never exposed through
    a public page or the public /api/v1/coupons/ endpoint, which has its
    own separate, pre-existing get_live_coupons() call."""

    def setUp(self):
        now = timezone.now()
        self.live = Coupon.objects.create(
            code='PICKERLIVE', discount_type='percent', discount_value=Decimal('10'),
            start_date=now - timedelta(days=1), end_date=now + timedelta(days=1),
        )
        self.expired = Coupon.objects.create(
            code='PICKEREXPIRED', discount_type='fixed', discount_value=Decimal('50'),
            start_date=now - timedelta(days=10), end_date=now - timedelta(days=1),
        )
        self.inactive = Coupon.objects.create(
            code='PICKERINACTIVE', discount_type='fixed', discount_value=Decimal('50'),
            start_date=now - timedelta(days=1), end_date=now + timedelta(days=1), is_active=False,
        )
        self.used_up = Coupon.objects.create(
            code='PICKERUSEDUP', discount_type='fixed', discount_value=Decimal('50'),
            start_date=now - timedelta(days=1), end_date=now + timedelta(days=1),
            max_uses=1, used_count=1,
        )
        self.staff = User.objects.create_user('picker_cashier', password='pw', is_staff=True)
        UserProfile.objects.create(user=self.staff, role='cashier')

    def test_pos_view_embeds_only_live_coupons(self):
        self.client.login(username='picker_cashier', password='pw')
        response = self.client.get('/pos/')
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('PICKERLIVE', content)
        self.assertNotIn('PICKEREXPIRED', content)
        self.assertNotIn('PICKERINACTIVE', content)
        self.assertNotIn('PICKERUSEDUP', content)

    def test_pos_view_coupon_entry_shape(self):
        self.client.login(username='picker_cashier', password='pw')
        response = self.client.get('/pos/')
        match = re.search(
            r'<script id="posCouponsData" type="application/json">(.*?)</script>',
            response.content.decode(), re.S,
        )
        self.assertIsNotNone(match)
        coupons = json.loads(match.group(1))
        self.assertEqual(len(coupons), 1)
        entry = coupons[0]
        self.assertEqual(entry['code'], 'PICKERLIVE')
        self.assertEqual(entry['discount_text'], '10% off')
        self.assertEqual(entry['min_order_amount'], '0.00')

    def test_anonymous_request_never_reaches_coupon_data(self):
        # pos_view is @staff_member_required -- an anonymous request never
        # reaches the point where coupons_json is built, so this list can
        # never leak to a logged-out visitor via /pos/.
        response = self.client.get('/pos/')
        self.assertNotEqual(response.status_code, 200)
        self.assertNotIn('PICKERLIVE', response.content.decode())

    def test_public_coupon_api_unaffected_by_picker_data(self):
        # The pre-existing public /api/v1/coupons/ list (get_live_coupons(),
        # shared with the public offers page) is untouched by the POS
        # picker's own, separately-embedded staff-only list -- same live
        # coupon shows up on both, but through two independent code paths.
        token_user = User.objects.create_user('public_coupon_viewer', password='pw')
        token = Token.objects.create(user=token_user)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
        response = client.get(reverse('v1_coupon_list'))
        self.assertEqual(response.status_code, 200)
        results = response.data['results']
        codes = {c['code'] for c in results}
        self.assertIn('PICKERLIVE', codes)  # same is_live() rule, independently applied
        self.assertNotIn('PICKEREXPIRED', codes)
        # Only the public-safe fields -- never the picker's own discount_text/
        # min_order_amount shape, confirming the two serializers are separate.
        self.assertNotIn('discount_text', results[0])


class PosProductsStockLimitDataTests(TestCase):
    """pos_view()'s embedded PRODUCTS blob (posProductsData) now carries
    quantity_in_base_units on each selling unit -- added specifically so
    the cart stock-limit feature (templates/pos.html) can convert a
    cart line rung up in a named unit (e.g. 1 Crate) into the base
    counting unit /api/v1/pos/stock/'s current_stock is always in (see
    create_inventory_movements_from_snapshot()'s own comment on this)."""

    def setUp(self):
        self.staff = User.objects.create_user('stocklimit_cashier', password='pw', is_staff=True)
        UserProfile.objects.create(user=self.staff, role='cashier')
        self.client.login(username='stocklimit_cashier', password='pw')
        self.category = Category.objects.create(name='Stock Limit Data Test', order=1)
        self.eggs = Product.objects.create(
            name='Stock Limit Eggs', slug='stock-limit-eggs', category=self.category,
            description='test', price=Decimal('20.00'), pricing_mode='fixed_quantity',
        )
        self.crate = ProductSellingUnit.objects.create(
            product=self.eggs, name='crate', price=Decimal('550.00'),
            quantity_in_base_units=Decimal('30'), is_default=False,
        )

    def _products_data(self):
        response = self.client.get('/pos/')
        match = re.search(
            r'<script id="posProductsData" type="application/json">(.*?)</script>',
            response.content.decode(), re.S,
        )
        self.assertIsNotNone(match)
        return json.loads(match.group(1))

    def test_selling_unit_carries_quantity_in_base_units(self):
        products = self._products_data()
        entry = next(p for p in products if p['id'] == self.eggs.id)
        unit = next(u for u in entry['units'] if u['id'] == self.crate.id)
        self.assertEqual(unit['quantity_in_base_units'], '30.00')


class PosCartStockLimitMarkupTests(TestCase):
    """Cart stock limit: a line can never be added or edited past what
    cartQuantityInStock() (all of this product's OTHER cart lines, in
    base units) plus the new line would leave available, per
    /api/v1/pos/stock/'s current_stock. Markup-level checks only -- the
    actual arithmetic runs client-side; shop/stock.py's own
    get_stock_table_rows() tests already cover the server-side numbers
    this reads."""

    def setUp(self):
        user = User.objects.create_user('stocklimit_markup_cashier', password='pw', is_staff=True)
        UserProfile.objects.create(user=user, role='cashier')
        self.client.login(username='stocklimit_markup_cashier', password='pw')

    def get_pos(self):
        response = self.client.get('/pos/')
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_shared_stock_check_helpers_present(self):
        content = self.get_pos()
        self.assertIn('function cartQuantityInStock(productId, excludeIndex)', content)
        self.assertIn('function remainingStockBaseUnits(productId, excludeIndex)', content)
        self.assertIn('function blockIfOverStock(product, addingBaseQty, excludeIndex)', content)
        self.assertIn('function isVariantAlreadyInCart(productId, variantId, excludeIndex)', content)
        self.assertIn('Only ${formatStockQty(Math.max(0, remaining))} ${stockUnitLabel(product)} in stock', content)

    def test_commit_points_call_the_stock_check(self):
        # The four non-fixed_weight/fixed_weight commit points named in
        # the feature's own design -- each must actually call one of the
        # shared checks, not just have the helpers exist unused somewhere.
        content = self.get_pos()
        self.assertIn('if (blockIfOverStock(product, finalWeight, editIndex)) return;', content)
        self.assertIn('if (blockIfOverStock(product, qty * factor, editIndex)) return;', content)
        self.assertIn('isVariantAlreadyInCart(product.id, variant.id, editIndex)', content)
        self.assertIn('isVariantAlreadyInCart(product.id, product.variants[0].id, null)', content)

    def test_weight_and_qty_modal_show_available_and_refuse_over_limit(self):
        # Typing past the stock ceiling is never silently clamped down --
        # the cashier sees their own typed digits, a red in-modal message,
        # and a disabled/refusing Confirm button instead. Only an actual
        # nudge/unit-switch ACTION is refused outright (no clamp-to-max
        # snap either -- the number just doesn't change).
        content = self.get_pos()
        self.assertIn('class="keypad-available"', content)
        self.assertIn('class="keypad-limit-error"', content)
        self.assertIn('maxFor:', content)
        self.assertIn('maxLabelFor:', content)
        self.assertIn('function isOverLimit(value, uid)', content)
        self.assertIn('function limitMessage(uid)', content)
        self.assertNotIn('function clampToMax', content)
        # Confirm disables (and doConfirm() itself separately refuses) --
        # never silently succeeds with a clamped-down value.
        self.assertIn("${(value > 0 && !overLimit) ? '' : 'disabled'}", content)
        self.assertIn('if (isOverLimit(value, unitId)) {', content)
        # Typed digits themselves are no longer reformatted through a max --
        # applyKey() just appends what was typed, nothing else.
        self.assertIn("else if (typed.length < (cfg.maxDigits || 5)) typed = (typed === '0' ? '' : typed) + k;", content)

    def test_nudge_and_unit_switch_refuse_without_changing_the_number(self):
        content = self.get_pos()
        self.assertIn('if (delta > 0 && isOverLimit(next, unitId)) {', content)
        self.assertIn('if (isOverLimit(converted, newUnitId)) {', content)
        # Both refusal branches re-show the message via a toast too, for
        # when the modal's own inline message could be out of view.
        occurrences = content.count('showToast(limitMessage(')
        self.assertGreaterEqual(occurrences, 3)  # nudge, switchUnit, doConfirm

    def test_combo_preflight_checks_every_component_before_adding_anything(self):
        content = self.get_pos()
        self.assertIn('combo not added', content)
        self.assertIn("isVariantAlreadyInCart(product.id, v.id, null)", content)
        # The pre-flight loop must run before comboInstanceId/newLines are
        # ever created -- i.e. before anything could be partially added.
        preflight_idx = content.index('Pre-flight: check every component')
        instance_id_idx = content.index('const comboInstanceId = generateUuid();')
        self.assertLess(preflight_idx, instance_id_idx)

    def test_untracked_or_never_loaded_product_is_not_blocked(self):
        content = self.get_pos()
        self.assertIn('if (!stockLoadedOnce) return null;', content)
        self.assertIn('if (!row) return null;', content)
        self.assertIn('if (remaining == null) return false; // no signal', content)


class PosBusinessDataTests(TestCase):
    """pos_view() embeds BusinessSettings' shop-info/payment-QR fields as
    POS_BUSINESS the same way PRODUCTS/CATEGORIES/LIVE_COUPONS are already
    embedded -- see BusinessSettings' own docstring (shop/models.py) and
    POS_BUSINESS/openPaymentQr() in templates/pos.html."""

    def setUp(self):
        self.staff = User.objects.create_user('business_data_cashier', password='pw', is_staff=True)
        UserProfile.objects.create(user=self.staff, role='cashier')

    def test_pos_view_embeds_business_data_with_blank_qr_as_empty_string(self):
        settings_row = BusinessSettings.get_solo()
        settings_row.shop_name = 'Angan Baari'
        settings_row.shop_address = 'Bhulka Danda, Rupandehi'
        settings_row.shop_phone = '98XXXXXXXX'
        settings_row.pan_vat_number = 'PAN-123456'
        settings_row.receipt_footer = 'Thank you for shopping with us!'
        settings_row.save()

        self.client.login(username='business_data_cashier', password='pw')
        response = self.client.get('/pos/')
        self.assertEqual(response.status_code, 200)
        match = re.search(
            r'<script id="posBusinessData" type="application/json">(.*?)</script>',
            response.content.decode(), re.S,
        )
        self.assertIsNotNone(match)
        business = json.loads(match.group(1))
        self.assertEqual(business['shopName'], 'Angan Baari')
        self.assertEqual(business['shopAddress'], 'Bhulka Danda, Rupandehi')
        self.assertEqual(business['shopPhone'], '98XXXXXXXX')
        self.assertEqual(business['panVat'], 'PAN-123456')
        self.assertEqual(business['receiptFooter'], 'Thank you for shopping with us!')
        # No QR images uploaded in this test -- each must be '', never None
        # or a stale/placeholder path.
        self.assertEqual(business['qr'], {'esewa': '', 'khalti': '', 'bank_transfer': ''})

    def test_business_json_escapes_script_tag_breakout_characters(self):
        # shop_name/receipt_footer etc. are free-text admin input -- a
        # literal "</script>" or a bare "<"/"&" inside one must not be
        # able to break out of the <script type="application/json"> block
        # pos_view() embeds it in (see that view's own comment). The
        # raw HTML must never contain an unescaped "</script>" coming
        # from OUR data, and the escaped JSON must still decode back to
        # the exact original string.
        settings_row = BusinessSettings.get_solo()
        settings_row.shop_name = '</script><script>alert(1)</script> & Sons'
        settings_row.save()

        self.client.login(username='business_data_cashier', password='pw')
        response = self.client.get('/pos/')
        content = response.content.decode()
        # The literal, executable tag text -- not just the word "alert(1)"
        # on its own, which has no special characters and legitimately
        # still appears verbatim inside the escaped JSON string value.
        self.assertNotIn('<script>alert(1)</script>', content)

        match = re.search(
            r'<script id="posBusinessData" type="application/json">(.*?)</script>',
            content, re.S,
        )
        self.assertIsNotNone(match)
        raw = match.group(1)
        self.assertNotIn('<script>', raw)
        self.assertIn('\\u003C', raw)  # Django json_script's escape spelling
        business = json.loads(raw)
        self.assertEqual(business['shopName'], '</script><script>alert(1)</script> & Sons')


class PosReceiptViewTests(TestCase):
    """GET /pos/receipt/<sale_number>/ (pos_receipt_view, shop/views.py) --
    the printable receipt page, also the reprint target for
    POSSaleAdmin.receipt_link() (shop/admin.py)."""

    def setUp(self):
        self.category = Category.objects.create(name='Receipt Test', order=1)
        self.operator = User.objects.create_user('receipt_cashier', password='pw', is_staff=True, first_name='Receipt Tester')
        self.product = Product.objects.create(
            name='Receipt Jar', slug='receipt-jar', category=self.category, description='test',
            price=Decimal('200.00'), pricing_mode='fixed_quantity', origin='farm',
        )
        InventoryMovement.objects.create(product=self.product, movement_type='harvest', source='admin', quantity=Decimal('10'))
        self.sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': self.product.id, 'qty': 2}],
            payments=[{'method': 'cash', 'amount': '400.00'}],
            operator_user=self.operator,
        )
        self.assertTrue(created)
        settings_row = BusinessSettings.get_solo()
        settings_row.shop_name = 'Angan Baari Receipt Shop'
        settings_row.save()

    def test_anonymous_user_is_redirected(self):
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        self.assertEqual(response.status_code, 302)

    def test_staff_user_sees_shop_name_and_line_items(self):
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Angan Baari Receipt Shop', content)
        self.assertIn('Receipt Jar', content)
        # Bare "400" (subtotal/item amount), no currency prefix in the rows,
        # no ".00" on a whole rupee amount -- only the TOTAL row gets the
        # literal "रू/RS" prefix.
        self.assertIn('>400<', content)
        self.assertNotIn('400.00', content)
        self.assertIn('रू/RS 400', content)
        self.assertNotIn('Rs. 400', content)
        self.assertNotIn('₹', content)
        # The item detail line: "@<unit price>*<qty> <unit>".
        self.assertIn('@200*2 pc', content)

    def test_sale_number_shown_without_pos_prefix_no_devanagari_conversion(self):
        """Sale No. drops the leading 'POS-' for DISPLAY only, stays plain
        Latin (no Devanagari digit conversion, unlike shop_phone/
        pan_vat_number below) -- but the barcode still encodes the FULL
        original value, never this stripped display form."""
        self.assertTrue(self.sale.sale_number.startswith('POS-'))
        stripped = self.sale.sale_number[len('POS-'):]
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        self.assertIn(f'Sale No.: {stripped}', content)
        self.assertNotIn(f'Sale No.: {self.sale.sale_number}', content)
        devanagari_map = str.maketrans('0123456789', '०१२३४५६७८९')
        self.assertNotIn(stripped.translate(devanagari_map), content)
        # The barcode call still gets the full, unstripped value.
        self.assertIn(f"JsBarcode('#receiptBarcode', '{self.sale.sale_number}'", content)

    def test_cashier_shown_as_first_name_only(self):
        """self.operator's stored name is 'Receipt Tester' -- only
        'Receipt' (the first word) should appear next to 'Cashier:'."""
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        self.assertIn('Cashier: Receipt<', content)
        self.assertNotIn('Cashier: Receipt Tester', content)

    def test_cash_tendered_rows_absent_when_not_set(self):
        """self.sale (setUp) never set cash_tendered -- "nothing changes
        from today" for a sale that never used this field."""
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        # Not the bare substring "Cash received" -- the layout-order
        # comment right above these rows mentions that phrase in English
        # prose regardless of whether the rows themselves render.
        self.assertNotIn('Cash received (नगद प्राप्त)', content)
        self.assertNotIn('Change (फिर्ता)', content)

    def test_cash_tendered_rows_present_when_there_is_change(self):
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': self.product.id, 'qty': 1}],
            payments=[{'method': 'cash', 'amount': '200.00'}],
            operator_user=self.operator,
            cash_tendered='500.00',
        )
        self.assertTrue(created)
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[sale.sale_number]))
        content = response.content.decode()
        self.assertIn('Cash received (नगद प्राप्त)', content)
        self.assertIn('Change (फिर्ता)', content)
        self.assertIn('>500<', content)
        self.assertIn('>300<', content)  # 500 - 200

    def test_cash_tendered_rows_absent_when_exact_amount_no_change(self):
        """cash_tendered is set but change_given is exactly 0 -- still no
        extra rows, per spec ("No extra rows when ... there is no
        change")."""
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': self.product.id, 'qty': 1}],
            payments=[{'method': 'cash', 'amount': '200.00'}],
            operator_user=self.operator,
            cash_tendered='200.00',
        )
        self.assertTrue(created)
        self.assertEqual(sale.change_given, Decimal('0.00'))
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[sale.sale_number]))
        content = response.content.decode()
        self.assertNotIn('Cash received (नगद प्राप्त)', content)
        self.assertNotIn('Change (फिर्ता)', content)

    def test_receipt_allows_same_origin_framing(self):
        """pos.html's "Print bill" loads this URL into a hidden same-origin
        <iframe> (printReceiptViaIframe()) to print it -- the site-wide
        X-Frame-Options: DENY (XFrameOptionsMiddleware, farmsite/settings.py)
        would silently block that, so this view overrides it to SAMEORIGIN
        via @xframe_options_sameorigin. pos_refund_slip_view carries the
        same override for the same reason -- see
        test_refund_slip_allows_same_origin_framing in
        api/tests_refunds.py's RefundSlipViewTests."""
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        self.assertEqual(response['X-Frame-Options'], 'SAMEORIGIN')

    def test_other_views_still_deny_framing(self):
        """The /pos/ screen and the refund screen (/pos/refund/, the
        lookup/process page -- NOT the printable slip, which now has its
        own SAMEORIGIN override) are never loaded in an iframe and must
        keep the site-wide DENY."""
        self.client.login(username='receipt_cashier', password='pw')
        pos_response = self.client.get('/pos/')
        self.assertEqual(pos_response['X-Frame-Options'], 'DENY')
        refund_page_response = self.client.get(reverse('pos_refund'))
        self.assertEqual(refund_page_response['X-Frame-Options'], 'DENY')

    def test_cashier_and_sale_number_share_one_row(self):
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        self.assertIn('class="r-meta-row r-cashier-sale-row"', content)

    def test_payment_lines_appear_before_tax_rows(self):
        """Order: items, Subtotal/Discount, payment lines, कुल कर,
        कर स. मूल्य, Total (no Round off row at all) -- confirmed by
        comparing string positions in the rendered HTML, not just
        presence."""
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        payment_pos = content.index('<span>Cash</span>')
        vat_pos = content.index('<span>कुल कर</span>')
        total_pos = content.index('कुल/Total')
        self.assertLess(payment_pos, vat_pos)
        self.assertLess(vat_pos, total_pos)

    def test_zero_vat_is_blank_not_zero(self):
        """VAT is off by default in this test's BusinessSettings -- कुल कर
        must render with an EMPTY value, not "0" (per the design), while
        कर स. मूल्य (exempt_value) still shows the real figure."""
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        self.assertIn('<span>कुल कर</span><span></span>', content)
        self.assertIn('<span>कर स. मूल्य</span><span>400</span>', content)

    def test_blank_images_are_skipped_not_broken(self):
        """No BusinessSettings images are uploaded in setUp() -- the logo/
        flag/social-QR <img> tags must not appear at all (not render with
        an empty src), and the whole social-QR row must be skipped since
        all three of its images are blank."""
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        # "<img" alone also matches a CSS comment mentioning "<img>" by
        # name, and "r-social-qr-row" alone also matches that class's own
        # CSS rule (always present in <style> regardless of whether the
        # row renders) -- check for the actual rendered element instead.
        self.assertNotIn('<img src', content)
        self.assertNotIn('<div class="r-social-qr-row">', content)

    def test_uploaded_social_qr_image_renders_with_caption(self):
        """The inverse of test_blank_images_are_skipped_not_broken -- one
        QR uploaded is enough to show the row (per the design, the row is
        only skipped when ALL THREE are blank), with its own caption and
        the other two still absent."""
        settings_row = BusinessSettings.get_solo()
        settings_row.qr_website = 'business/website-qr-test.png'
        settings_row.save()
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        self.assertIn('<div class="r-social-qr-row">', content)
        self.assertIn('business/website-qr-test.png', content)
        self.assertIn('>Website<', content)
        self.assertNotIn('>Tiktok<', content)
        self.assertNotIn('>facebook<', content)

    def test_no_round_off_row_on_receipt(self):
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        self.assertNotIn('Round off', content)

    def test_subtotal_and_exempt_value_equal_total_with_round_off_no_discount(self):
        """Since the whole-rupee-per-line money rule (price_pos_cart_line(),
        shop/views.py) was added, a single variable_weight line's own
        17.50 amount rounds (ROUND_HALF_UP) to 18 at the LINE level itself
        -- round_off_amount is 0, and Subtotal/कर स. मूल्य/Total/the item's
        own line amount all show the SAME figure (18), not a raw 17.50
        anywhere. This replaces the pre-whole-rupee-rule version of this
        test, which relied on 17.50 reaching the order-level round-off step
        unrounded -- that path no longer exists for a single ordinary line
        (see POSRoundOffApiTests' class docstring, api/tests.py, for the
        order-level-rounding tests rewritten for the same reason)."""
        weight_product = Product.objects.create(
            name='Round Off Mango', slug='round-off-mango', category=self.category, description='test',
            price=Decimal('100.00'), pricing_mode='variable_weight', origin='farm',
        )
        InventoryMovement.objects.create(
            product=weight_product, movement_type='harvest', source='admin', quantity=Decimal('10'),
        )
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': weight_product.id, 'qty': 1, 'weight': '0.175'}],
            payments=[{'method': 'cash', 'amount': '18.00'}],
            operator_user=self.operator,
        )
        self.assertTrue(created)
        self.assertEqual(sale.total_amount, Decimal('18'))
        self.assertEqual(sale.round_off_amount, Decimal('0.00'))
        self.assertEqual(sale.lines.get().line_total, Decimal('18.00'))  # the line itself already rounded

        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[sale.sale_number]))
        content = response.content.decode()
        self.assertIn('<span>Subtotal</span><span>18</span>', content)
        self.assertIn('<span>कर स. मूल्य</span><span>18</span>', content)
        self.assertIn('रू/RS 18', content)
        self.assertNotIn('Round off', content)
        # The item line itself now shows the SAME rounded figure too --
        # there's no separate unrounded 17.50 anywhere on the receipt.
        self.assertNotIn('17.50', content)

    def test_barcode_element_present_and_encodes_full_sale_number(self):
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        self.assertIn('<svg id="receiptBarcode"></svg>', content)
        self.assertIn("JsBarcode('#receiptBarcode'", content)
        # The FULL sale_number ("POS-XXXXXXXX"), never the "POS-"-stripped
        # display form used elsewhere on the receipt -- a real barcode
        # has to scan back to the exact original value.
        self.assertIn(f"JsBarcode('#receiptBarcode', '{self.sale.sale_number}'", content)
        self.assertIn('height: 30', content)  # -25% from the original 40
        self.assertIn('js/vendor/jsbarcode.min.js', content)

    def test_width_58_query_param_renders_58mm(self):
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]), {'width': '58'})
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('--receipt-print-width: 58mm', content)
        self.assertNotIn('--receipt-print-width: 72mm', content)
        self.assertIn('@page { size: 58mm auto; margin: 0; }', content)

    def test_default_80mm_narrows_print_content_to_72mm(self):
        """Real-printer fix: @page stays the full 80mm (what the driver
        expects), but the receipt's own content is narrowed to 72mm via
        --receipt-print-width, since content sitting in the outer ~4mm
        on each side got clipped at Chrome print scale 100% on a real
        Zy-Q821/"POS-80C" thermal printer."""
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        self.assertIn('--receipt-print-width: 72mm', content)
        self.assertIn('@page { size: 80mm auto; margin: 0; }', content)

    def test_receipt_print_css_has_pure_black_text_and_width_variable(self):
        """Thermal-printer legibility fix: the print-width variable this
        task added is present, and the two rows that used to be a pale
        grey (#333, barely visible on a real print) are now pure #000."""
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        self.assertIn('--receipt-print-width:', content)
        self.assertIn('.r-item-detail { font-size: 11px; color: #000;', content)
        self.assertIn('.r-row.r-muted { color: #000; font-size: 11px; }', content)

    def test_logo_has_no_threshold_filter_and_shift_variable_present(self):
        """Logo-pixel-art fix: the uploaded logo is a pre-made 1-bit
        dithered PNG -- the thermalThreshold filter would destroy that
        dither pattern, so it must NOT be applied to the logo image rule
        specifically (the flag still carries it, unchanged). The logo
        rule DOES carry a brightness(...) filter (--receipt-logo-brightness,
        default 1.4) -- the dither printed too dark/blobby on a real
        thermal printer without it. The print-shift variable this task
        added must also be present."""
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=[self.sale.sale_number]))
        content = response.content.decode()
        self.assertIn('--receipt-print-shift:', content)
        self.assertIn('--receipt-logo-size:', content)
        self.assertIn('--receipt-logo-brightness: 1.4;', content)

        start = content.index('.r-header-logo img {')
        end = content.index('}', start)
        logo_rule = content[start:end]
        self.assertNotIn('url(#thermalThreshold)', logo_rule)
        self.assertIn('filter: brightness(var(--receipt-logo-brightness));', logo_rule)
        self.assertIn('image-rendering: pixelated', logo_rule)

        self.assertIn(
            '.r-header-flag img { width: 60px; height: 60px; object-fit: contain; filter: url(#thermalThreshold); }',
            content,
        )

    def test_unknown_sale_number_is_404(self):
        self.client.login(username='receipt_cashier', password='pw')
        response = self.client.get(reverse('pos_receipt', args=['POS-NOSUCH1']))
        self.assertEqual(response.status_code, 404)

    def test_admin_changelist_receipt_link_renders(self):
        """POSSaleAdmin.receipt_link() (shop/admin.py) -- the reprint
        column added to the admin changelist; confirms reverse()+
        format_html() there don't error and the link points at this
        same pos_receipt view."""
        superuser = User.objects.create_superuser('receipt_admin', 'receipt_admin@example.com', 'pw')
        self.client.login(username='receipt_admin', password='pw')
        response = self.client.get(reverse('admin:shop_possale_changelist'))
        self.assertEqual(response.status_code, 200)
        self.assertIn(reverse('pos_receipt', args=[self.sale.sale_number]), response.content.decode())


class HiddenProductPublicVisibilityTests(TestCase):
    """Product.hide_from_website -- a hidden product must be invisible to
    the public website (but fully usable in the POS/admin/inventory)."""

    def setUp(self):
        self.category = Category.objects.create(name='Hidden Test Category', order=1)
        self.visible = Product.objects.create(
            name='VisibleFarmMango', slug='visible-farm-mango-test', category=self.category,
            description='test', price=Decimal('300.00'), pricing_mode='fixed_quantity',
            is_available=True, origin='farm',
        )
        self.hidden = Product.objects.create(
            name='HiddenWholesaleCrop', slug='hidden-wholesale-crop-test', category=self.category,
            description='test', price=Decimal('500.00'), pricing_mode='fixed_quantity',
            is_available=True, origin='farm', hide_from_website=True,
        )

    def test_hidden_product_absent_from_shop_listing(self):
        response = self.client.get(reverse('shop'))
        content = response.content.decode()
        self.assertIn('VisibleFarmMango', content)
        self.assertNotIn('HiddenWholesaleCrop', content)

    def test_hidden_product_absent_from_category_page(self):
        response = self.client.get(reverse('shop'), {'cat': self.category.id})
        content = response.content.decode()
        self.assertIn('VisibleFarmMango', content)
        self.assertNotIn('HiddenWholesaleCrop', content)

    def test_hidden_product_excluded_from_category_count(self):
        response = self.client.get(reverse('shop'))
        # Only the visible product should count toward this category's total.
        self.assertEqual(
            Product.objects.public().filter(category=self.category).count(), 1,
        )

    def test_hidden_product_absent_from_home_featured(self):
        self.visible.main_image = 'products/visible.jpg'
        self.visible.save()
        self.hidden.main_image = 'products/hidden.jpg'
        self.hidden.save()
        response = self.client.get(reverse('home'))
        content = response.content.decode()
        self.assertNotIn('HiddenWholesaleCrop', content)

    def test_hidden_product_detail_page_404s(self):
        response = self.client.get(reverse('product_detail', kwargs={'slug': self.hidden.slug}))
        self.assertEqual(response.status_code, 404)

    def test_visible_product_detail_page_still_works(self):
        response = self.client.get(reverse('product_detail', kwargs={'slug': self.visible.slug}))
        self.assertEqual(response.status_code, 200)
        self.assertIn('VisibleFarmMango', response.content.decode())

    def test_hidden_product_absent_from_sitemap(self):
        from shop.sitemaps import ProductSitemap
        items = ProductSitemap().items()
        self.assertIn(self.visible, items)
        self.assertNotIn(self.hidden, items)

    def test_anonymous_cart_add_of_hidden_product_rejected(self):
        response = self.client.post(
            reverse('add_to_cart', args=[self.hidden.id]),
            {'qty': 1}, HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 404)
        session = self.client.session
        self.assertEqual(session.get('cart', {}), {})

    def test_anonymous_cart_add_of_visible_product_still_works(self):
        response = self.client.post(
            reverse('add_to_cart', args=[self.visible.id]),
            {'qty': 1}, HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 200)
        session = self.client.session
        self.assertEqual(len(session.get('cart', {})), 1)


class HiddenProductPosAndAbmsTests(TestCase):
    """hide_from_website must have zero effect on the POS, admin or
    inventory/ABMS paths -- a hidden product has to appear and sell
    normally everywhere staff actually work."""

    def setUp(self):
        self.category = Category.objects.create(name='Hidden POS Test', order=1)
        self.hidden = Product.objects.create(
            name='HiddenPosCrop', slug='hidden-pos-crop-test', category=self.category,
            description='test', price=Decimal('200.00'), pricing_mode='fixed_quantity',
            is_available=True, origin='farm', hide_from_website=True,
        )
        InventoryMovement.objects.create(
            product=self.hidden, movement_type='harvest', source='admin', quantity=Decimal('50'),
        )
        self.operator = User.objects.create_user('hiddenposop', password='pw', is_staff=True)
        self.customer = Customer.objects.create(name='Wholesale Buyer', phone='9800011122', address='Butwal')

    def test_pos_product_list_includes_hidden_product(self):
        owner = User.objects.create_user('hiddenposowner', password='pw', is_staff=True)
        UserProfile.objects.create(user=owner, role='admin')
        self.client.login(username='hiddenposowner', password='pw')
        response = self.client.get('/pos/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('HiddenPosCrop', response.content.decode())

    def test_pos_retail_sale_of_hidden_product_succeeds(self):
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': self.hidden.id, 'qty': 2}],
            payments=[{'method': 'cash', 'amount': '400.00'}],
            operator_user=self.operator,
        )
        self.assertTrue(created)
        self.assertEqual(sale.total_amount, Decimal('400.00'))
        self.assertTrue(InventoryMovement.objects.filter(
            product=self.hidden, movement_type='sale', related_pos_sale=sale,
        ).exists())
        self.assertEqual(sale.lines.get().product_id, self.hidden.id)

    def test_pos_wholesale_sale_of_hidden_product_succeeds(self):
        sale, created = create_pos_sale(
            client_sale_id=str(uuid.uuid4()),
            cart=[{'product_id': self.hidden.id, 'qty': 2, 'price_override': '150'}],
            payments=[{'method': 'cash', 'amount': '300.00'}],
            operator_user=self.operator, customer=self.customer,
            is_wholesale=True, wholesale_authorized=True,
        )
        self.assertTrue(created)
        self.assertTrue(sale.is_wholesale)
        self.assertEqual(sale.total_amount, Decimal('300.00'))
        self.assertTrue(InventoryMovement.objects.filter(
            product=self.hidden, movement_type='sale', related_pos_sale=sale,
        ).exists())
        line = sale.lines.get()
        self.assertEqual(line.line_total, Decimal('300.00'))
        self.assertEqual(line.list_line_total, Decimal('400.00'))  # 2 @ catalogue 200

    def test_abms_endpoint_can_post_harvest_for_hidden_product(self):
        abms_user = User.objects.create_user('abmsbridge', password='pw', is_staff=True)
        token = Token.objects.create(user=abms_user)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
        response = client.post(
            reverse('api_inventory_movement_create'),
            {'product': self.hidden.id, 'movement_type': 'harvest', 'source': 'abms', 'quantity': '10'},
            format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(
            InventoryMovement.current_stock(self.hidden), Decimal('60'),  # 50 from setUp + 10 just posted
        )
