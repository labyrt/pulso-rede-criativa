"""MFA pending screen is code-only; no-MFA flows never show a code field.

Bug (21/12/2026): the pending screen showed a filled "Senha" field above
the authenticator code. The template marked the credential labels
``hidden``, but ``.stack-form label { display:grid }`` overrode the UA
``[hidden]`` rule, and the remember-device checkbox inherited the
full-width 54px text-input styling, rendering giant.
"""

import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from . import mfa as mfa_lib
from .models import MfaCredential

User = get_user_model()
PASSWORD = "senha-forte-123"


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class MfaPendingScreenTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="luna", email="luna@test.dev", password=PASSWORD
        )
        self.secret = mfa_lib.generate_secret()
        credential = MfaCredential(user=self.user, is_active=True)
        credential.set_secret(self.secret)
        credential.save()
        self.browser = Client(enforce_csrf_checks=True)
        # Social-login session: authenticated, MFA not yet verified.
        self.browser.force_login(self.user)

    def test_pending_screen_has_no_email_or_password_field(self):
        response = self.browser.get("/entrar/?mfa=pendente")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Confirme que é você", content)
        self.assertIn("autenticação em dois fatores ativada", content)
        self.assertIn('name="mfa_code"', content)
        self.assertIn("Confirmar código", content)
        self.assertIn('id="mfa-logout"', content)
        # No credential inputs at all in the rendered HTML (not just hidden):
        # nothing for the browser to autofill or show.
        self.assertNotIn('name="identifier"', content)
        self.assertNotIn('name="password"', content)
        self.assertNotIn("E-mail ou usuário", content)
        self.assertNotIn(">Senha<", content)
        self.assertNotIn("Esqueci minha senha", content)
        self.assertNotIn("Crie sua conta", content)

    def test_remember_device_label_has_no_parenthetical(self):
        content = self.browser.get("/entrar/?mfa=pendente").content.decode()
        self.assertIn("Lembrar este dispositivo por 30 dias", content)
        self.assertNotIn("pula só o código", content)
        self.assertIn('class="remember-device"', content)


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class NoMfaNeverSeesCodeFieldTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="bia", email="bia@test.dev", password=PASSWORD
        )
        self.browser = Client(enforce_csrf_checks=True)

    def post_json(self, url, payload):
        self.browser.get("/entrar/")
        csrf = self.browser.cookies["csrftoken"].value
        return self.browser.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )

    def test_login_page_code_field_starts_hidden(self):
        content = self.browser.get("/entrar/").content.decode()
        self.assertIn("Entre no seu espaço", content)
        self.assertIn('id="mfa-code-field" hidden', content)
        self.assertNotIn("Confirme que é você", content)
        self.assertNotIn("pula só o código", content)

    def test_register_page_has_no_code_field(self):
        content = self.browser.get("/criar-conta/").content.decode()
        self.assertNotIn('name="mfa_code"', content)
        self.assertNotIn("aplicativo autenticador", content)
        self.assertNotIn("remember_device", content)

    def test_password_login_without_mfa_needs_no_code(self):
        response = self.post_json(
            "/api/v1/auth/login/",
            {"identifier": "bia@test.dev", "password": PASSWORD},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("mfa_required", response.json())
        # Straight into the app, no pending step.
        self.assertEqual(self.browser.get("/app/").status_code, 200)

    def test_social_session_without_mfa_is_not_pending(self):
        # Authenticated session (as social login creates) for an account
        # with MFA off: no code step, /entrar/ goes straight to the app.
        self.browser.force_login(self.user)
        status = self.browser.get("/api/v1/auth/mfa/status/")
        self.assertEqual(status.status_code, 200)
        self.assertFalse(status.json()["pending_verification"])
        response = self.browser.get("/entrar/", follow=True)
        self.assertEqual(
            [url for url, _ in response.redirect_chain], ["/app/"]
        )
        self.assertNotIn(
            "Confirme que é você", response.content.decode()
        )
