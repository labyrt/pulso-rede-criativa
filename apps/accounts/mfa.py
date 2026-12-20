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
    for counter in (current, current - 1, current + 1):
        if counter <= last_used_counter:
            continue
        if hmac.compare_digest(_hotp(secret, counter), normalized):
            return counter
    return None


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
