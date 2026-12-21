"""TOTP (RFC 6238) helpers for optional MFA, using only the standard library.

The shared secret is never stored in plain text: callers persist it through
``apps.common.crypto`` (Fernet at rest), the same boundary used for Pix keys.
Recovery codes are stored only as keyed HMAC-SHA256 hashes.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

from django.conf import settings

ISSUER = "PULSO"
PERIOD = 30
DIGITS = 6
RECOVERY_CODE_COUNT = 10
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 15 * 60
SESSION_VERIFIED_KEY = "pulso_mfa_verified_user_id"
# Cached "does this user have active MFA?" answer for the session gate, so
# the middleware does not query the database on every request. The cache is
# short-lived and bound to the user id; enabling MFA elsewhere takes effect
# within SESSION_STATE_TTL_SECONDS at the latest.
SESSION_STATE_KEY = "pulso_mfa_state"
SESSION_STATE_TTL_SECONDS = 5 * 60
# A pending (unconfirmed) setup secret is only valid for a short window.
SETUP_TTL_SECONDS = 15 * 60
# "Remember this device": skips only the second step, never the password.
TRUSTED_DEVICE_COOKIE = "pulso_mfa_device"
TRUSTED_DEVICE_DAYS = 30


def generate_secret() -> str:
    """Return a new 160-bit base32 TOTP secret."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _hotp(secret: str, counter: int) -> str:
    padded = secret.upper() + "=" * (-len(secret) % 8)
    key = base64.b32decode(padded)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10**DIGITS)).zfill(DIGITS)


def totp_code(secret: str, *, at_time: float | None = None) -> str:
    counter = int((time.time() if at_time is None else at_time) // PERIOD)
    return _hotp(secret, counter)


def verify_totp(secret: str, code: str, *, last_used_counter: int = -1, at_time: float | None = None):
    """Return the matched counter, or None. Rejects replayed counters."""
    normalized = "".join(str(code or "").split())
    if len(normalized) != DIGITS or not normalized.isdigit() or not secret:
        return None
    current = int((time.time() if at_time is None else at_time) // PERIOD)
    # Evaluate every candidate counter so timing does not reveal which
    # window (if any) matched.
    matched = None
    for counter in (current, current - 1, current + 1):
        candidate = _hotp(secret, counter)
        if counter > last_used_counter and hmac.compare_digest(candidate, normalized):
            matched = counter
    return matched


def provisioning_uri(secret: str, username: str) -> str:
    label = quote(f"{ISSUER}:{username}")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(ISSUER)}"
        f"&algorithm=SHA1&digits={DIGITS}&period={PERIOD}"
    )


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no ambiguous 0/O/1/I/L
    codes = []
    for _ in range(count):
        raw = "".join(secrets.choice(alphabet) for _ in range(12))
        codes.append(f"{raw[:4]}-{raw[4:8]}-{raw[8:]}")
    return codes


def normalize_recovery_code(code: str) -> str:
    return "".join(ch for ch in str(code or "").upper() if ch.isalnum())


def hash_recovery_code(user_id: int, code: str) -> str:
    message = f"pulso-mfa-recovery:{user_id}:{normalize_recovery_code(code)}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def _keyed_hash(purpose: str, value: str) -> str:
    message = f"pulso-{purpose}:{value}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def generate_trusted_device_token() -> str:
    """Random bearer token for the remember-device cookie (256 bits)."""
    return secrets.token_urlsafe(32)


def hash_trusted_device_token(token: str) -> str:
    return _keyed_hash("mfa-trusted-device", str(token or ""))


def trusted_device_for(user, raw_token):
    """Return the live trusted-device row for this user/token, or None.

    The token is bound to the user's own credential: a cookie issued to
    another account (or after MFA was disabled/re-enabled) never matches.
    Expired rows are deleted opportunistically.
    """
    if not raw_token or user is None or not getattr(user, "pk", None):
        return None
    from django.utils import timezone

    from .models import MfaTrustedDevice

    device = (
        MfaTrustedDevice.objects.select_related("credential")
        .filter(
            credential__user_id=user.pk,
            credential__is_active=True,
            token_hash=hash_trusted_device_token(raw_token),
        )
        .first()
    )
    if device is None:
        return None
    now = timezone.now()
    if device.expires_at <= now:
        device.delete()
        return None
    # Avoid a write on every request; refresh last_used_at at most hourly.
    if device.last_used_at is None or (now - device.last_used_at).total_seconds() > 3600:
        device.last_used_at = now
        device.save(update_fields=["last_used_at"])
    return device


def create_trusted_device(credential) -> str:
    """Persist a new trusted device and return the raw cookie token."""
    from datetime import timedelta

    from django.utils import timezone

    from .models import MfaTrustedDevice

    raw = generate_trusted_device_token()
    MfaTrustedDevice.objects.create(
        credential=credential,
        token_hash=hash_trusted_device_token(raw),
        expires_at=timezone.now() + timedelta(days=TRUSTED_DEVICE_DAYS),
    )
    return raw


def session_mfa_pending(request) -> bool:
    """True when a session-authenticated user still owes an MFA code.

    Mirrors MfaSessionMiddleware: active credential, session not verified
    and no valid remembered-device cookie. Pages that bounce signed-in
    users into the app (landing, /entrar/) must check this first, or the
    middleware sends them back to /entrar/ and the browser loops with
    ERR_TOO_MANY_REDIRECTS.
    """
    user = getattr(request, "user", None)
    if (
        user is None
        or not user.is_authenticated
        or request.session.get("_auth_user_id") is None
        or request.session.get(SESSION_VERIFIED_KEY) == user.pk
    ):
        return False
    from .models import MfaCredential

    if not MfaCredential.objects.filter(user=user, is_active=True).exists():
        return False
    return trusted_device_for(user, request.COOKIES.get(TRUSTED_DEVICE_COOKIE)) is None


def record_security_event(user, event: str, request=None) -> None:
    """Append an audit row. Never stores codes, secrets or raw IPs/agents."""
    from .models import MfaSecurityEvent

    ip_hash = ""
    agent_hash = ""
    if request is not None:
        meta = getattr(request, "META", {}) or {}
        forwarded = meta.get("HTTP_X_FORWARDED_FOR", "")
        ip = forwarded.split(",")[0].strip() if forwarded else meta.get("REMOTE_ADDR", "")
        if ip:
            ip_hash = _keyed_hash("mfa-audit-ip", ip)
        agent = meta.get("HTTP_USER_AGENT", "")
        if agent:
            agent_hash = _keyed_hash("mfa-audit-agent", agent)
    MfaSecurityEvent.objects.create(
        user=user if getattr(user, "pk", None) else None,
        event=event,
        ip_hash=ip_hash,
        user_agent_hash=agent_hash,
    )
