from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from . import mfa as mfa_lib
from .models import MfaCredential

User = get_user_model()
PASSWORD = "VeryStrong!123"


class MfaTests(TestCase):
    def setUp(self):
        cache.clear()  # auth throttling is cache-backed
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="luna", email="luna@test.dev", password=PASSWORD
        )

    def enable_mfa(self):
        """Run setup+confirm through the API; return (secret, recovery_codes)."""
        self.client.force_authenticate(self.user)
        setup = self.client.post(reverse("mfa-setup"), {"password": PASSWORD}, format="json")
        self.assertEqual(setup.status_code, 200)
        secret = setup.data["secret"]
        confirm = self.client.post(
            reverse("mfa-confirm"), {"code": mfa_lib.totp_code(secret)}, format="json"
        )
        self.assertEqual(confirm.status_code, 200)
        self.assertTrue(confirm.data["enabled"])
        self.client.force_authenticate(None)
        self.client.logout()
        return secret, confirm.data["recovery_codes"]

    def login(self, **extra):
        payload = {"identifier": "luna", "password": PASSWORD}
        payload.update(extra)
        return self.client.post(reverse("login"), payload, format="json")

    def test_user_without_mfa_logs_in_as_before(self):
        response = self.login()
        self.assertEqual(response.status_code, 200)
        self.assertIn("_auth_user_id", self.client.session)

    def test_setup_secret_is_encrypted_at_rest(self):
        self.client.force_authenticate(self.user)
        setup = self.client.post(reverse("mfa-setup"), {"password": PASSWORD}, format="json")
        self.assertIn("otpauth://totp/", setup.data["otpauth_url"])
        self.assertIn("<svg", setup.data["qr_svg"])
        credential = MfaCredential.objects.get(user=self.user)
        self.assertFalse(credential.is_active)
        self.assertNotIn(setup.data["secret"], credential.secret_ciphertext)
        self.assertEqual(credential.secret, setup.data["secret"])

    def test_confirm_rejects_wrong_code_and_stays_pending(self):
        self.client.force_authenticate(self.user)
        self.client.post(reverse("mfa-setup"), {"password": PASSWORD}, format="json")
        response = self.client.post(reverse("mfa-confirm"), {"code": "000000"}, format="json")
        # 000000 could theoretically be the real code; only assert rejection
        # when it is not.
        credential = MfaCredential.objects.get(user=self.user)
        if mfa_lib.totp_code(credential.secret) != "000000":
            self.assertEqual(response.status_code, 400)
            self.assertFalse(credential.is_active)

    def test_login_without_code_is_blocked_and_creates_no_session(self):
        self.enable_mfa()
        response = self.login()
        self.assertEqual(response.status_code, 401)
        self.assertTrue(response.data["mfa_required"])
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_login_with_wrong_code_is_blocked(self):
        secret, _ = self.enable_mfa()
        wrong = "000000" if mfa_lib.totp_code(secret) != "000000" else "111111"
        response = self.login(mfa_code=wrong)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_login_with_valid_code_succeeds_and_code_cannot_replay(self):
        secret, _ = self.enable_mfa()
        # Confirm consumed the current counter; use the next window's code by
        # rewinding last_used_counter is not possible, so log in with a code
        # from the following period via direct counter reset simulation:
        credential = MfaCredential.objects.get(user=self.user)
        credential.last_used_counter = -1
        credential.save(update_fields=["last_used_counter"])
        code = mfa_lib.totp_code(secret)
        response = self.login(mfa_code=code)
        self.assertEqual(response.status_code, 200)
        self.assertIn("_auth_user_id", self.client.session)
        self.client.logout()
        replay = self.login(mfa_code=code)
        self.assertEqual(replay.status_code, 400)

    def test_recovery_code_works_exactly_once(self):
        _, codes = self.enable_mfa()
        self.assertEqual(len(codes), mfa_lib.RECOVERY_CODE_COUNT)
        response = self.login(mfa_code=codes[0])
        self.assertEqual(response.status_code, 200)
        self.client.logout()
        again = self.login(mfa_code=codes[0])
        self.assertEqual(again.status_code, 400)
        # Stored only as hashes, never in plain text.
        credential = MfaCredential.objects.get(user=self.user)
        stored = set(credential.recovery_codes.values_list("code_hash", flat=True))
        self.assertNotIn(codes[1].replace("-", ""), stored)
        self.assertEqual(credential.recovery_codes.filter(used_at__isnull=True).count(), len(codes) - 1)

    def test_disable_requires_password_and_code(self):
        secret, _ = self.enable_mfa()
        credential = MfaCredential.objects.get(user=self.user)
        credential.last_used_counter = -1
        credential.save(update_fields=["last_used_counter"])
        self.client.force_authenticate(self.user)
        wrong_password = self.client.post(
            reverse("mfa-disable"),
            {"password": "wrong-password", "code": mfa_lib.totp_code(secret)},
            format="json",
        )
        self.assertEqual(wrong_password.status_code, 400)
        self.assertTrue(MfaCredential.objects.filter(user=self.user, is_active=True).exists())
        ok = self.client.post(
            reverse("mfa-disable"),
            {"password": PASSWORD, "code": mfa_lib.totp_code(secret)},
            format="json",
        )
        self.assertEqual(ok.status_code, 200)
        self.assertFalse(ok.data["enabled"])
        self.assertFalse(MfaCredential.objects.filter(user=self.user).exists())

    def test_enabling_mfa_revokes_existing_tokens(self):
        Token.objects.create(user=self.user)
        self.enable_mfa()
        self.assertFalse(Token.objects.filter(user=self.user).exists())

    def test_social_style_session_is_gated_until_code_verified(self):
        secret, _ = self.enable_mfa()
        credential = MfaCredential.objects.get(user=self.user)
        credential.last_used_counter = -1
        credential.save(update_fields=["last_used_counter"])
        # Simulate allauth/native login: session exists, no MFA verification.
        self.client.force_login(self.user)
        blocked = self.client.get(reverse("me"))
        self.assertEqual(blocked.status_code, 403)
        self.assertTrue(blocked.json()["mfa_required"])
        status_response = self.client.get(reverse("mfa-status"))
        self.assertTrue(status_response.data["pending_verification"])
        verify = self.client.post(
            reverse("mfa-verify"), {"code": mfa_lib.totp_code(secret)}, format="json"
        )
        self.assertEqual(verify.status_code, 200)
        self.assertEqual(self.client.get(reverse("me")).status_code, 200)

    def test_lockout_after_repeated_wrong_codes(self):
        secret, _ = self.enable_mfa()
        wrong = "000000" if mfa_lib.totp_code(secret) != "000000" else "111111"
        for _ in range(mfa_lib.MAX_FAILED_ATTEMPTS):
            self.assertEqual(self.login(mfa_code=wrong).status_code, 400)
        credential = MfaCredential.objects.get(user=self.user)
        credential.last_used_counter = -1
        credential.save(update_fields=["last_used_counter"])
        locked = self.login(mfa_code=mfa_lib.totp_code(secret))
        self.assertEqual(locked.status_code, 400)
