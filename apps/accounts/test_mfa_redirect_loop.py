"""Regression: social session with MFA pending must not redirect-loop.

Bug (21/12/2026): MfaSessionMiddleware sent /app/ to
/entrar/?mfa=pendente, but auth_page bounced any authenticated user back
to /app/, so the browser died with ERR_TOO_MANY_REDIRECTS even after
clearing cookies.
"""

import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from . import mfa as mfa_lib
from .models import MfaCredential, MfaRecoveryCode, MfaTrustedDevice

User = get_user_model()
PASSWORD = "senha-forte-123"


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class MfaRedirectLoopTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="luna", email="luna@test.dev", password=PASSWORD
        )
        self.secret = mfa_lib.generate_secret()
        self.credential = MfaCredential(user=self.user, is_active=True)
        self.credential.set_secret(self.secret)
        self.credential.save()
        self.browser = Client(enforce_csrf_checks=True)
        # Simulate the social-login session: authenticated, MFA unverified.
        self.browser.force_login(self.user)

    def post_json(self, url, payload):
        csrf = self.browser.cookies["csrftoken"].value
        return self.browser.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )

    def test_app_redirects_once_to_code_entry_without_loop(self):
        response = self.browser.get("/app/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [url for url, _ in response.redirect_chain],
            ["/entrar/?mfa=pendente"],
        )
        content = response.content.decode()
        self.assertIn("Confirme que é você", content)
        self.assertIn('id="mfa-code-field"', content)
        self.assertNotIn('id="mfa-code-field" hidden', content)
        self.assertIn("código de recuperação", content)
        self.assertIn('id="mfa-logout"', content)

    def test_home_and_login_page_do_not_loop(self):
        for path in ("/", "/entrar/", "/entrar/?mfa=pendente"):
            with self.subTest(path=path):
                response = self.browser.get(path, follow=True)
                self.assertEqual(response.status_code, 200)
                self.assertLessEqual(len(response.redirect_chain), 1)
                self.assertIn("Confirme que é você", response.content.decode())

    def test_verifying_code_releases_access(self):
        self.browser.get("/entrar/?mfa=pendente")
        verify = self.post_json(
            "/api/v1/auth/mfa/verify/", {"code": mfa_lib.totp_code(self.secret)}
        )
        self.assertEqual(verify.status_code, 200, verify.content)
        response = self.browser.get("/app/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain, [])
        # Signed-in and verified: /entrar/ goes to the app, no loop back.
        response = self.browser.get("/entrar/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [url for url, _ in response.redirect_chain], ["/app/"]
        )

    def test_recovery_code_releases_access(self):
        code = mfa_lib.generate_recovery_codes(1)[0]
        MfaRecoveryCode.objects.create(
            credential=self.credential,
            code_hash=mfa_lib.hash_recovery_code(self.user.pk, code),
        )
        self.browser.get("/entrar/?mfa=pendente")
        verify = self.post_json("/api/v1/auth/mfa/verify/", {"code": code})
        self.assertEqual(verify.status_code, 200, verify.content)
        self.assertEqual(self.browser.get("/app/").status_code, 200)

    def test_logout_from_pending_state_breaks_loop(self):
        self.browser.get("/entrar/?mfa=pendente")
        logout = self.post_json("/api/v1/auth/logout/", {})
        self.assertIn(logout.status_code, (200, 204))
        response = self.browser.get("/entrar/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain, [])
        self.assertIn("Entre no seu espaço", response.content.decode())

    def test_valid_remembered_device_skips_code_without_loop(self):
        raw = mfa_lib.create_trusted_device(self.credential)
        self.browser.cookies[mfa_lib.TRUSTED_DEVICE_COOKIE] = raw
        response = self.browser.get("/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [url for url, _ in response.redirect_chain], ["/app/"]
        )

    def test_expired_remembered_device_lands_on_code_entry(self):
        raw = mfa_lib.create_trusted_device(self.credential)
        MfaTrustedDevice.objects.update(
            expires_at=timezone.now() - timedelta(days=1)
        )
        self.browser.cookies[mfa_lib.TRUSTED_DEVICE_COOKIE] = raw
        response = self.browser.get("/app/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [url for url, _ in response.redirect_chain],
            ["/entrar/?mfa=pendente"],
        )
        self.assertIn("Confirme que é você", response.content.decode())

    def test_api_still_returns_403_mfa_required(self):
        response = self.browser.get("/api/v1/auth/me/")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.json()["mfa_required"])
