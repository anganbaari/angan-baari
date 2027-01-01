"""Signed, expiring password-reset tokens.

Replaces the old cache-based scheme (``cache.set('pwd_reset_<uuid>', ...)``):
with no CACHES setting Django uses per-process LocMemCache, so on a
multi-worker deploy the reset-confirm request could land on a different
worker than the one that minted the token and fail with "invalid or
expired" on a fresh link, and a worker restart killed every outstanding
link. A signed token needs no server-side storage at all -- it carries the
user id plus a fingerprint of the user's current password hash, signed
with SECRET_KEY and timestamped by django.core.signing.

The password-hash fingerprint is what keeps the token single-use without
storage: completing a reset (or any other password change) changes the
hash, so the same link can never be replayed afterwards. Only a truncated
SHA-256 of the (already salted) hash goes in the payload, never the hash
itself -- the payload is merely base64, readable by whoever holds the link.

The token is still just an opaque string in the emailed link, so both the
traditional /account/reset-password/<token>/ page and the API's
password-reset-confirm endpoint keep their existing contract, and a token
minted by either path still works on the other.
"""
import hashlib

from django.contrib.auth.models import User
from django.core import signing

_SALT = 'shop.password_reset'
_MAX_AGE_SECONDS = 3600  # 1 hour, same TTL the cache scheme used


def _fingerprint(user):
    return hashlib.sha256(user.password.encode()).hexdigest()[:16]


def make_password_reset_token(user):
    return signing.dumps(
        {'uid': user.pk, 'fp': _fingerprint(user)},
        salt=_SALT,
    )


def get_user_for_password_reset_token(token):
    """The User this token was minted for, or None if it is malformed,
    expired, tampered with, or no longer matches the account's current
    password (already used, or the password changed since it was sent)."""
    if not token:
        return None
    try:
        payload = signing.loads(token, salt=_SALT, max_age=_MAX_AGE_SECONDS)
    except signing.BadSignature:
        return None
    if not isinstance(payload, dict):
        return None
    user = User.objects.filter(pk=payload.get('uid')).first()
    if user is None or payload.get('fp') != _fingerprint(user):
        return None
    return user
