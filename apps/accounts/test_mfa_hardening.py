"""Hardening round: recovery regeneration, trusted devices, audit, expiry,
admin reset/cleanup commands and an authenticator-app simulation over HTTP."""

import base64
import hashlib
import hmac
import io
import json
import struct
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from . import mfa as mfa_lib
from .models import MfaCredential, MfaSecurityEvent, MfaTrustedDevice

User = get_user_model()
PASSWORD = "VeryStrong!123"


def authenticator_app_code(otpauth_url: str) -> str:
    """Compute TOTP the way an authenticator app does, from the otpauth URL.

    Deliberately independent from apps.accounts.mfa so the integration test
    catches format/parameter drift between provisioning and verification.
    """
    query = parse_qs(urlparse(otpauth_url).query)
    secret = query["secret"][0]
    digits = int(query.get("digits", ["6"])[0])
    period = int(query.get("period", ["30"])[0])
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    counter = int(time.time() // period)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10**digits)).zfill(digits)


class MfaHardeningTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="luna", email="luna@test.dev", password=PASSWORD
        )

    def enable_mfa(self, client=None):
        client = client or self.client
        client.force_authenticate(self.user)
        setup = client.post(
            reverse("mfa-setup"), {"password": PASSWORD}, format="json"
        )
        self.assertEqual(setup.status_code, 200, setup.content)
        secret = setup.data["secret"]
        confirm = client.post(
            reverse("mfa-confirm"), {"code": mfa_lib.totp_code(secret)}, format="json"
        )
        self.assertEqual(confirm.status_code, 200, confirm.content)
        client.force_authenticate(None)
        client.logout()
        credential = MfaCredential.objects.get(user=self.user)
        credential.last_used_counter = -1  # allow immediate login in tests
        credential.save(update_fields=["last_used_counter"])
        return secret, confirm.data["recovery_codes"]

    def browser_logout(self, client=None):
        client = client or self.client
        device = client.cookies.get(mfa_lib.TRUSTED_DEVICE_COOKIE)
        value = device.value if device else None
        client.post(reverse("logout"))
        client.logout()
        if value:
            client.cookies[mfa_lib.TRUSTED_DEVICE_COOKIE] = value

    def login(self, client=None, **extra):
        client = client or self.client
        payload = {"identifier": "luna", "password": PASSWORD}
        payload.update(extra)
        return client.post(reverse("login"), payload, format="json")

    # -- setup hardening -------------------------------------------------
    def test_setup_requires_current_password(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            reverse("mfa-setup"), {"password": "wrong-password"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(MfaCredential.objects.filter(user=self.user).exists())
        self.assertTrue(
            MfaSecurityEvent.objects.filter(
                user=self.user, event="mfa_setup_wrong_password"
            ).exists()
        )

    def test_pending_setup_expires(self):
        self.client.force_authenticate(self.user)
        setup = self.client.post(
            reverse("mfa-setup"), {"password": PASSWORD}, format="json"
        )
        credential = MfaCredential.objects.get(user=self.user)
        credential.setup_expires_at = timezone.now() - timedelta(seconds=1)
        credential.save(update_fields=["setup_expires_at"])
        response = self.client.post(
            reverse("mfa-confirm"),
            {"code": mfa_lib.totp_code(setup.data["secret"])},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(MfaCredential.objects.filter(user=self.user).exists())

    def test_confirm_wrong_codes_lock_out(self):
        self.client.force_authenticate(self.user)
        setup = self.client.post(
            reverse("mfa-setup"), {"password": PASSWORD}, format="json"
        )
        secret = setup.data["secret"]
        wrong = "000000" if mfa_lib.totp_code(secret) != "000000" else "111111"
        for _ in range(mfa_lib.MAX_FAILED_ATTEMPTS):
            self.assertEqual(
                self.client.post(
                    reverse("mfa-confirm"), {"code": wrong}, format="json"
                ).status_code,
                400,
            )
        locked = self.client.post(
            reverse("mfa-confirm"), {"code": mfa_lib.totp_code(secret)}, format="json"
        )
        self.assertEqual(locked.status_code, 429)
        self.assertFalse(MfaCredential.objects.get(user=self.user).is_active)

    # -- recovery code regeneration --------------------------------------
    def test_regenerate_recovery_codes_invalidates_old_set(self):
        secret, old_codes = self.enable_mfa()
        self.client.force_authenticate(self.user)
        wrong = self.client.post(
            reverse("mfa-recovery-regenerate"),
            {"password": "wrong-password", "code": mfa_lib.totp_code(secret)},
            format="json",
        )
        self.assertEqual(wrong.status_code, 400)
        response = self.client.post(
            reverse("mfa-recovery-regenerate"),
            {"password": PASSWORD, "code": mfa_lib.totp_code(secret)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        new_codes = response.data["recovery_codes"]
        self.assertEqual(len(new_codes), mfa_lib.RECOVERY_CODE_COUNT)
        self.assertTrue(set(new_codes).isdisjoint(old_codes))
        self.client.force_authenticate(None)
        self.client.logout()
        self.assertEqual(self.login(mfa_code=old_codes[0]).status_code, 400)
        self.assertEqual(self.login(mfa_code=new_codes[0]).status_code, 200)
        self.assertTrue(
            MfaSecurityEvent.objects.filter(
                user=self.user, event="mfa_recovery_codes_regenerated"
            ).exists()
        )

    # -- trusted devices --------------------------------------------------
    def test_remember_device_skips_only_second_step(self):
        secret, _ = self.enable_mfa()
        response = self.login(mfa_code=mfa_lib.totp_code(secret), remember_device=True)
        self.assertEqual(response.status_code, 200)
        cookie = response.cookies[mfa_lib.TRUSTED_DEVICE_COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        # Only the hash is stored.
        device = MfaTrustedDevice.objects.get()
        self.assertNotIn(cookie.value, device.token_hash)
        self.browser_logout()
        # Password is still required: wrong password does not log in.
        bad = self.client.post(
            reverse("login"),
            {"identifier": "luna", "password": "wrong-password"},
            format="json",
        )
        self.assertEqual(bad.status_code, 400)
        self.assertNotIn("_auth_user_id", self.client.session)
        # Correct password + remembered device: no code needed.
        ok = self.login()
        self.assertEqual(ok.status_code, 200)
        self.assertIn("_auth_user_id", self.client.session)

    def test_trusted_device_cookie_is_bound_to_the_account(self):
        secret, _ = self.enable_mfa()
        self.login(mfa_code=mfa_lib.totp_code(secret), remember_device=True)
        stolen = self.client.cookies[mfa_lib.TRUSTED_DEVICE_COOKIE].value
        self.client.logout()
        other = User.objects.create_user(
            username="sol", email="sol@test.dev", password=PASSWORD
        )
        other_client = APIClient()
        other_client.cookies[mfa_lib.TRUSTED_DEVICE_COOKIE] = stolen
        # Other account has no MFA; give it MFA and confirm the cookie of
        # luna does not satisfy sol's second step.
        self.user, original = other, self.user
        try:
            self.enable_mfa(client=other_client)
        finally:
            self.user = original
        other_client.cookies[mfa_lib.TRUSTED_DEVICE_COOKIE] = stolen
        response = other_client.post(
            reverse("login"),
            {"identifier": "sol", "password": PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, 401)
        self.assertTrue(response.data["mfa_required"])

    def test_expired_trusted_device_does_not_skip_code(self):
        secret, _ = self.enable_mfa()
        self.login(mfa_code=mfa_lib.totp_code(secret), remember_device=True)
        self.browser_logout()
        MfaTrustedDevice.objects.update(expires_at=timezone.now() - timedelta(days=1))
        response = self.login()
        self.assertEqual(response.status_code, 401)
        self.assertFalse(MfaTrustedDevice.objects.exists())  # cleaned up

    def test_revoke_trusted_devices_requires_password(self):
        secret, _ = self.enable_mfa()
        self.login(mfa_code=mfa_lib.totp_code(secret), remember_device=True)
        wrong = self.client.post(
            reverse("mfa-devices-revoke"), {"password": "wrong-password"}, format="json"
        )
        self.assertEqual(wrong.status_code, 400)
        self.assertTrue(MfaTrustedDevice.objects.exists())
        ok = self.client.post(
            reverse("mfa-devices-revoke"), {"password": PASSWORD}, format="json"
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.data["revoked"], 1)
        self.assertFalse(MfaTrustedDevice.objects.exists())
        self.browser_logout()
        self.assertEqual(self.login().status_code, 401)

    def test_password_change_revokes_trusted_devices_and_tokens(self):
        secret, _ = self.enable_mfa()
        self.login(mfa_code=mfa_lib.totp_code(secret), remember_device=True)
        Token.objects.create(user=self.user)
        response = self.client.patch(
            reverse("me"), {"password": "OutraSenhaForte!456"}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(MfaTrustedDevice.objects.exists())
        self.assertFalse(Token.objects.filter(user=self.user).exists())
        # Session survives the password change.
        self.assertEqual(self.client.get(reverse("me")).status_code, 200)
        self.assertTrue(
            MfaSecurityEvent.objects.filter(
                user=self.user, event="password_changed_devices_revoked"
            ).exists()
        )

    def test_social_session_with_trusted_device_passes_middleware(self):
        secret, _ = self.enable_mfa()
        self.login(mfa_code=mfa_lib.totp_code(secret), remember_device=True)
        cookie_value = self.client.cookies[mfa_lib.TRUSTED_DEVICE_COOKIE].value
        self.browser_logout()
        # Simulate social login: session exists, MFA not verified, but the
        # remembered-device cookie is present.
        self.client.cookies[mfa_lib.TRUSTED_DEVICE_COOKIE] = cookie_value
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("me")).status_code, 200)

    # -- audit ------------------------------------------------------------
    def test_audit_trail_records_events_without_secrets(self):
        secret, codes = self.enable_mfa()
        self.login(mfa_code=codes[0])
        events = set(
            MfaSecurityEvent.objects.filter(user=self.user).values_list("event", flat=True)
        )
        self.assertIn("mfa_setup_started", events)
        self.assertIn("mfa_enabled", events)
        self.assertIn("mfa_recovery_code_used", events)
        for event in MfaSecurityEvent.objects.filter(user=self.user):
            self.assertNotIn(secret, event.ip_hash + event.user_agent_hash)
            self.assertNotIn(codes[0].replace("-", ""), event.ip_hash)

    # -- management commands ---------------------------------------------
    def test_reset_mfa_command(self):
        secret, _ = self.enable_mfa()
        Token.objects.create(user=self.user)
        out = io.StringIO()
        call_command("reset_mfa", "luna", "--yes", stdout=out)
        self.assertFalse(MfaCredential.objects.filter(user=self.user).exists())
        self.assertFalse(Token.objects.filter(user=self.user).exists())
        self.assertTrue(
            MfaSecurityEvent.objects.filter(user=self.user, event="mfa_admin_reset").exists()
        )
        self.assertEqual(self.login().status_code, 200)

    def test_cleanup_mfa_command(self):
        secret, codes = self.enable_mfa()
        self.login(mfa_code=codes[0])
        credential = MfaCredential.objects.get(user=self.user)
        credential.recovery_codes.filter(used_at__isnull=False).update(
            used_at=timezone.now() - timedelta(days=40)
        )
        MfaTrustedDevice.objects.create(
            credential=credential,
            token_hash="0" * 64,
            expires_at=timezone.now() - timedelta(days=1),
        )
        pending_user = User.objects.create_user(
            username="rio", email="rio@test.dev", password=PASSWORD
        )
        pending = MfaCredential(user=pending_user)
        pending.set_secret(mfa_lib.generate_secret())
        pending.setup_expires_at = timezone.now() - timedelta(minutes=1)
        pending.save()
        call_command("cleanup_mfa", stdout=io.StringIO())
        self.assertFalse(MfaTrustedDevice.objects.exists())
        self.assertFalse(MfaCredential.objects.filter(user=pending_user).exists())
        self.assertEqual(
            credential.recovery_codes.filter(used_at__isnull=True).count(),
            len(codes) - 1,
        )
        self.assertTrue(MfaCredential.objects.filter(user=self.user, is_active=True).exists())


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class AuthenticatorAppIntegrationTests(TestCase):
    """Full HTTP flow with CSRF, computing codes like a real authenticator."""

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="luna", email="luna@test.dev", password=PASSWORD
        )
        self.browser = Client(enforce_csrf_checks=True)

    def post_json(self, url, payload):
        csrf = self.browser.cookies["csrftoken"].value
        return self.browser.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )

    def test_setup_confirm_logout_login_with_app_code_and_recovery(self):
        # Login page sets the CSRF cookie like a real browser visit.
        self.assertEqual(self.browser.get("/entrar/").status_code, 200)
        login = self.post_json(
            "/api/v1/auth/login/", {"identifier": "luna", "password": PASSWORD}
        )
        self.assertEqual(login.status_code, 200, login.content)

        setup = self.post_json("/api/v1/auth/mfa/setup/", {"password": PASSWORD})
        self.assertEqual(setup.status_code, 200, setup.content)
        otpauth_url = setup.json()["otpauth_url"]
        self.assertTrue(otpauth_url.startswith("otpauth://totp/PULSO%3Aluna"))

        confirm = self.post_json(
            "/api/v1/auth/mfa/confirm/", {"code": authenticator_app_code(otpauth_url)}
        )
        self.assertEqual(confirm.status_code, 200, confirm.content)
        recovery_codes = confirm.json()["recovery_codes"]
        self.assertEqual(len(recovery_codes), 10)

        self.assertEqual(self.post_json("/api/v1/auth/logout/", {}).status_code, 204)

        # Password alone is not enough anymore.
        blocked = self.post_json(
            "/api/v1/auth/login/", {"identifier": "luna", "password": PASSWORD}
        )
        self.assertEqual(blocked.status_code, 401)
        self.assertTrue(blocked.json()["mfa_required"])

        # The confirm step consumed the current counter (anti-replay), so a
        # real user would wait for the next code; use a recovery code here,
        # then verify a fresh app code works after rewinding the counter to
        # simulate the next 30s window.
        recovery_login = self.post_json(
            "/api/v1/auth/login/",
            {"identifier": "luna", "password": PASSWORD, "mfa_code": recovery_codes[0]},
        )
        self.assertEqual(recovery_login.status_code, 200, recovery_login.content)
        self.assertEqual(self.browser.get("/api/v1/auth/me/").status_code, 200)
        self.post_json("/api/v1/auth/logout/", {})

        credential = MfaCredential.objects.get(user=self.user)
        credential.last_used_counter = -1
        credential.save(update_fields=["last_used_counter"])
        app_login = self.post_json(
            "/api/v1/auth/login/",
            {
                "identifier": "luna",
                "password": PASSWORD,
                "mfa_code": authenticator_app_code(otpauth_url),
                "remember_device": True,
            },
        )
        self.assertEqual(app_login.status_code, 200, app_login.content)
        self.assertIn(mfa_lib.TRUSTED_DEVICE_COOKIE, app_login.cookies)
        self.post_json("/api/v1/auth/logout/", {})

        # Remembered device: password only, no code.
        remembered = self.post_json(
            "/api/v1/auth/login/", {"identifier": "luna", "password": PASSWORD}
        )
        self.assertEqual(remembered.status_code, 200, remembered.content)
