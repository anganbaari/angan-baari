import sys
from pathlib import Path
from dotenv import load_dotenv
from django.urls import reverse_lazy
from django.templatetags.static import static
import os

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.getenv('SECRET_KEY')
DEBUG = os.getenv('DEBUG', 'False') == 'True'

# POS PIN hash pepper (UserProfile.set_pin/check_pin, shop/models.py). Unset
# by default, so those methods fall back to SECRET_KEY exactly as before
# this setting existed -- nothing changes in behaviour until this is
# actually set in the environment. Once set, rotating SECRET_KEY alone no
# longer invalidates every staff PIN; rotating THIS value does.
PIN_HASH_SECRET = os.environ.get('PIN_HASH_SECRET')


def _env_bool(name, default):
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


# True only under `manage.py test` -- used below to keep the HTTPS
# hardening defaults from breaking the test client's plain-HTTP requests.
_RUNNING_TESTS = 'test' in sys.argv

ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv(
        'ALLOWED_HOSTS',
        'anganbaari.pythonanywhere.com,anganbaari.com,www.anganbaari.com,127.0.0.1,localhost',
    ).split(',')
    if host.strip()
]

CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        'CSRF_TRUSTED_ORIGINS',
        'https://anganbaari.com,https://www.anganbaari.com,https://anganbaari.pythonanywhere.com',
    ).split(',')
    if origin.strip()
]

INSTALLED_APPS = [
    # Must come before django.contrib.admin -- unfold overrides admin
    # templates/the admin site itself (see its AppConfig.ready()), which
    # only takes effect if it's listed first.
    'unfold',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.sitemaps',
    'rest_framework',
    'rest_framework.authtoken',
    'corsheaders',
    'shop',
    'api',
]

# django-unfold admin theme config. Deliberately pinned to 0.91.0 in
# requirements.txt (the newest release still compatible with Python 3.11 --
# see Angan-Baari-Knowledge/03-Decisions/Decision-Log.md), so this config
# shape is specific to that version, not necessarily "latest" unfold docs.
UNFOLD = {
    "SITE_TITLE": "Angan Baari",
    "SITE_HEADER": "Angan Baari",
    # Responsive sidebar tweaks (icon-only rail 768-1279px, narrower phone
    # drawer, click-outside-to-close) -- see static/css/admin-theme.css
    # and static/js/admin-theme.js for why these can't be done by
    # reconfiguring Unfold itself. Lambdas so static() resolves at
    # request time, not at settings-module import time.
    "STYLES": [lambda request: static("css/admin-theme.css")],
    "SCRIPTS": [lambda request: static("js/admin-theme.js")],
    "SIDEBAR": {
        "show_search": True,
        "navigation": [
            {
                "title": "Shortcuts",
                "separator": True,
                "items": [
                    {"title": "POS", "icon": "point_of_sale", "link": reverse_lazy("pos")},
                    {"title": "Reports & Dashboard", "icon": "dashboard", "link": reverse_lazy("dashboard")},
                ],
            },
            {
                "title": "Shop",
                "separator": True,
                "items": [
                    {"title": "Products", "icon": "inventory_2", "link": reverse_lazy("admin:shop_product_changelist")},
                    {"title": "Categories", "icon": "category", "link": reverse_lazy("admin:shop_category_changelist")},
                    {"title": "Offers", "icon": "local_offer", "link": reverse_lazy("admin:shop_offer_changelist")},
                    {"title": "Coupons", "icon": "redeem", "link": reverse_lazy("admin:shop_coupon_changelist")},
                ],
            },
            {
                "title": "Orders",
                "separator": True,
                "items": [
                    {"title": "Product orders", "icon": "shopping_cart", "link": reverse_lazy("admin:shop_productorder_changelist")},
                    {"title": "Contact messages", "icon": "mail", "link": reverse_lazy("admin:shop_contactmessage_changelist")},
                    {"title": "Newsletter", "icon": "campaign", "link": reverse_lazy("admin:shop_newslettersubscriber_changelist")},
                ],
            },
            {
                "title": "POS",
                "separator": True,
                "items": [
                    {"title": "POS sales", "icon": "point_of_sale", "link": reverse_lazy("admin:shop_possale_changelist")},
                    {"title": "Refunds", "icon": "receipt_long", "link": reverse_lazy("admin:shop_refund_changelist")},
                    {"title": "Customers", "icon": "group", "link": reverse_lazy("admin:shop_customer_changelist")},
                    {"title": "Credit transactions", "icon": "credit_score", "link": reverse_lazy("admin:shop_credittransaction_changelist")},
                ],
            },
            {
                "title": "Inventory",
                "separator": True,
                "items": [
                    {"title": "Inventory movements", "icon": "inventory", "link": reverse_lazy("admin:shop_inventorymovement_changelist")},
                    {"title": "Crop batches", "icon": "agriculture", "link": reverse_lazy("admin:shop_cropbatch_changelist")},
                    {"title": "Purchase batches", "icon": "local_shipping", "link": reverse_lazy("admin:shop_purchasebatch_changelist")},
                    {"title": "Farm assets", "icon": "warehouse", "link": reverse_lazy("admin:shop_farmasset_changelist")},
                    {"title": "Cost entries", "icon": "payments", "link": reverse_lazy("admin:shop_costentry_changelist")},
                ],
            },
            {
                "title": "Settings",
                "separator": True,
                "items": [
                    {"title": "Business settings", "icon": "settings", "link": reverse_lazy("admin:shop_businesssettings_changelist")},
                    {"title": "Revenue targets", "icon": "trending_up", "link": reverse_lazy("admin:shop_revenuetarget_changelist")},
                    {"title": "Users", "icon": "manage_accounts", "link": reverse_lazy("admin:auth_user_changelist")},
                ],
            },
        ],
    },
}

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # Serves STATIC_ROOT under gunicorn/VPS deploys (DEBUG=False) where no
    # platform static layer exists; harmless on PythonAnywhere, which
    # serves /static/ itself before Django ever sees the request.
    'whitenoise.middleware.WhiteNoiseMiddleware',
    # Must run BEFORE corsheaders' CorsMiddleware: corsheaders short-circuits
    # *any* OPTIONS preflight globally (regardless of origin) before calling
    # down to the next middleware, so if it ran first it would swallow
    # /api/v1/ preflights before this middleware ever saw them. Placed here,
    # this middleware gets first refusal on /api/v1/ requests and defers
    # everything else (including ABMS's own preflights) to corsheaders below.
    'api.middleware.ApiV1CorsMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    # Needs request.user already resolved (AuthenticationMiddleware above),
    # since it only acts on authenticated staff GETs to /pos/ or /admin/ --
    # see shop/middleware.py for the on-demand daily backup it runs.
    'shop.middleware.OnDemandBackupMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

# CORS for the ABMS bridge only (/api/inventory/movements/, token-authed,
# POST). Untouched by the new /api/v1/ API — see api/middleware.py for why
# that gets its own separate, narrower CORS layer instead of sharing this one.
CORS_ALLOWED_ORIGINS = [
    'https://angan-baari.web.app',
]

# CORS for the new /api/v1/ read API only, used by a Next.js frontend on its
# own domain (enforced in api/middleware.py, not django-cors-headers).
# Comma-separated env var so this list can be changed without a code change;
# the default covers the Next.js dev server plus its deployed Vercel domain.
API_V1_CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        'API_V1_CORS_ALLOWED_ORIGINS',
        'http://localhost:3000,https://angan-baari-shop.vercel.app',
    ).split(',')
    if origin.strip()
]

# The Next.js frontend's own base URL — used to build links that must point
# at that app rather than this Django site's own pages, e.g. the
# password-reset email sent from api/views.py's PasswordResetRequestView.
# Single value (not a list like API_V1_CORS_ALLOWED_ORIGINS above), since a
# reset link can only point at one place. No trailing slash.
FRONTEND_BASE_URL = os.getenv('FRONTEND_BASE_URL', 'https://shop.anganbaari.com')

# This Django site's own base URL, for links that must point back at this
# site itself (not the Next.js frontend above) -- e.g. the cancel-order link
# in shop/emails.py's send_order_received_email(). Same env-driven
# convention as FRONTEND_BASE_URL/STOREFRONT_URL above. No trailing slash.
SITE_BASE_URL = os.getenv('SITE_BASE_URL', 'https://anganbaari.com')

# Storefront links switch (Phase 1 -- links only, no redirects): when set,
# shop/templatetags/storefront_tags.py's {% storefront_link %} tag points
# Shop/Cart/Checkout/Login/Signup/Profile/product-card links at this
# instead of the existing Django pages. Read the same way as
# FRONTEND_BASE_URL above, but defaults to empty -- unset, every one of
# those links behaves exactly as it does today (the Django page). No
# trailing slash, same convention as FRONTEND_BASE_URL.
STOREFRONT_URL = os.getenv('STOREFRONT_URL', '')

# Where `python manage.py backup_db` writes its gzip-compressed daily
# backups (shop/management/commands/backup_db.py) -- read the same
# env-driven way as FRONTEND_BASE_URL/STOREFRONT_URL above. Defaults to
# ~/backups (expanded at the point of use, not here, so this stays a
# plain string -- see that command's own backup_dir() helper).
BACKUP_DIR = os.getenv('BACKUP_DIR', '')

# PythonAnywhere's free tier has no scheduled tasks, so shop/middleware.py's
# OnDemandBackupMiddleware opportunistically runs backup_db once a day from
# inside an ordinary staff /pos/ or /admin/ request instead. Env-driven, same
# pattern as the other settings above; default True, set to '0'/'false'/'no'
# to disable (e.g. once a real scheduled task exists and this would just be
# redundant).
BACKUP_ON_DEMAND = os.getenv('BACKUP_ON_DEMAND', 'true').strip().lower() in ('1', 'true', 'yes')

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.TokenAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 50,
    # Scoped throttles (see throttle_classes/throttle_scope on the views in
    # api/views.py): strict per-IP caps on the public auth endpoints so
    # password guessing / reset-email spam / signup spam are bounded, and a
    # looser cap on guest order creation + cart quotes so order spam is
    # bounded without getting in a real shopper's way. Separate scopes per
    # endpoint so e.g. logging in never eats into the signup budget.
    # One TLS-terminating platform sits in front (PythonAnywhere / VPS
    # reverse proxy), so the client IP for throttling is the last
    # X-Forwarded-For entry. Without this, DRF keys throttles on the
    # whole X-Forwarded-For header, which a client can spoof per-request
    # to evade the caps below. Set NUM_PROXIES=0 if ever served directly.
    'NUM_PROXIES': int(os.getenv('NUM_PROXIES', '1')),
    'DEFAULT_THROTTLE_RATES': {
        'auth_login': '10/min',
        'auth_signup': '10/min',
        'auth_password_reset': '10/min',
        'orders': '30/min',
        'cart_quote': '30/min',
    },
}

ROOT_URLCONF = 'farmsite.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'shop.context_processors.storefront_url',
            ],
        },
    },
]

WSGI_APPLICATION = 'farmsite.wsgi.application'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'db.sqlite3',
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kathmandu'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Resend email (works on PythonAnywhere free tier)
RESEND_API_KEY = os.getenv('RESEND_API_KEY')
DEFAULT_FROM_EMAIL = 'Angan Baari <orders@anganbaari.com>'
ADMIN_EMAIL = 'anganbaari@gmail.com'

# Shared secret for the owner-only Rudra assistant (/api/rudra/). Unset or
# under 32 chars = the endpoints deny everything (see api.permissions.IsRudraToken).
RUDRA_API_TOKEN = os.getenv('RUDRA_API_TOKEN', '')

# Telegram notifications
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID')

# ImageKit (image storage/CDN)
IMAGEKIT_PUBLIC_KEY = os.getenv('IMAGEKIT_PUBLIC_KEY')
IMAGEKIT_PRIVATE_KEY = os.getenv('IMAGEKIT_PRIVATE_KEY')
IMAGEKIT_URL_ENDPOINT = os.getenv('IMAGEKIT_URL_ENDPOINT')

# --- Storage backend: use ONE of the two blocks below, not both ---
# Run `python -m django --version` in a Bash console to check yours.

# OPTION A — Django 4.2 or newer:
STORAGES = {
    "default": {
        "BACKEND": "shop.imagekit_storage.ImageKitStorage",
    },
    "staticfiles": {
        # Compressed (not manifest) storage: WhiteNoise serves these, and
        # the non-manifest variant never raises on a missing manifest
        # entry when collectstatic hasn't run (local dev, tests).
        "BACKEND": "whitenoise.storage.CompressedStaticFilesStorage",
    },
}

# Matches the PK type the existing migrations already use for shop's
# models (AutoField since migration 0003), so this silences models.W042
# without generating a migration for every model. api's AppConfig keeps
# its own BigAutoField default.
DEFAULT_AUTO_FIELD = 'django.db.models.AutoField'

# --- HTTPS hardening ---
# On by default whenever DEBUG is off (i.e. production), each individually
# overridable by env var -- e.g. set SECURE_SSL_REDIRECT=false if the
# platform in front already forces HTTPS and redirecting here loops.
# Defaults stay off under DEBUG and under `manage.py test`, where plain
# HTTP is expected (local dev server, test client).
_HTTPS_HARDENING_DEFAULT = not DEBUG and not _RUNNING_TESTS
SECURE_SSL_REDIRECT = _env_bool('SECURE_SSL_REDIRECT', _HTTPS_HARDENING_DEFAULT)
SESSION_COOKIE_SECURE = _env_bool('SESSION_COOKIE_SECURE', _HTTPS_HARDENING_DEFAULT)
CSRF_COOKIE_SECURE = _env_bool('CSRF_COOKIE_SECURE', _HTTPS_HARDENING_DEFAULT)
SECURE_HSTS_SECONDS = int(os.getenv(
    'SECURE_HSTS_SECONDS', '31536000' if _HTTPS_HARDENING_DEFAULT else '0',
))
SECURE_HSTS_INCLUDE_SUBDOMAINS = _env_bool(
    'SECURE_HSTS_INCLUDE_SUBDOMAINS', _HTTPS_HARDENING_DEFAULT,
)
# Not preloaded: preload is effectively irreversible and needs control of
# the registrable domain, which the pythonanywhere.com subdomain isn't.
SECURE_HSTS_PRELOAD = _env_bool('SECURE_HSTS_PRELOAD', False)
# The deploy sits behind a TLS-terminating platform (PythonAnywhere, or a
# VPS reverse proxy); trust its X-Forwarded-Proto so request.is_secure()
# (and therefore SECURE_SSL_REDIRECT above) reflects the real scheme
# instead of redirect-looping on the internal plain-HTTP hop.
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

# Auth settings
LOGIN_URL = '/account/login/'
LOGIN_REDIRECT_URL = '/shop/'
LOGOUT_REDIRECT_URL = '/'

SITE_ID = 1