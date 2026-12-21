import re

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from . import mfa as mfa_lib
from .models import MfaCredential, MfaTrustedDevice

User = get_user_model()
OLD_PW = "senha-antiga-forte-1"
NEW_PW = "senha-nova-forte-2"


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    },
)
class PasswordResetTests(TestCase):
    def setUp(self):
        cache.clear()  # auth throttling is cache-backed
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="luna", email="luna@test.dev", password=OLD_PW
        )

    def request_reset(self, email="luna@test.dev"):
        return self.client.post(
            reverse("password-reset"), {"email": email}, format="json"
        )

    def uid_token_from_email(self):
        self.assertEqual(len(mail.outbox), 1)
        match = re.search(r"/redefinir-senha/([^/]+)/([^/\s]+)/", mail.outbox[0].body)
        self.assertIsNotNone(match, mail.outbox[0].body)
        return match.group(1), match.group(2)

    def confirm(self, uid, token, new_pw=NEW_PW):
        return self.client.post(
            reverse("password-reset-confirm"),
            {"uid": uid, "token": token, "password": new_pw},
            format="json",
        )

    def test_login_page_has_forgot_password_link(self):
        response = Client().get("/entrar/")
        self.assertContains(response, "Esqueci minha senha")
        self.assertContains(response, "/esqueci-senha/")

    def test_request_pages_render(self):
        self.assertContains(Client().get("/esqueci-senha/"), "Esqueceu a senha?")
        uid = urlsafe_base64_encode(force_bytes(self.user.pk))
        token = default_token_generator.make_token(self.user)
        response = Client().get(f"/redefinir-senha/{uid}/{token}/")
        self.assertContains(response, "Crie uma nova senha")

    def test_allauth_reset_routes_redirect_to_custom_flow(self):
        response = Client().get("/accounts/password/reset/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/esqueci-senha/")

    def test_existing_and_unknown_email_get_identical_response(self):
        known = self.request_reset()
        self.assertEqual(known.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Redefinir sua senha", mail.outbox[0].subject)
        mail.outbox.clear()
        unknown = self.request_reset("ninguem@test.dev")
        self.assertEqual(unknown.status_code, 200)
        self.assertEqual(unknown.data, known.data)
        self.assertEqual(len(mail.outbox), 0)

    def test_valid_link_resets_and_new_password_logs_in(self):
        self.request_reset()
        uid, token = self.uid_token_from_email()
        response = self.confirm(uid, token)
        self.assertEqual(response.status_code, 200)
        old = self.client.post(
            reverse("login"),
            {"identifier": "luna", "password": OLD_PW},
            format="json",
        )
        self.assertEqual(old.status_code, 400)
        new = self.client.post(
            reverse("login"),
            {"identifier": "luna", "password": NEW_PW},
            format="json",
        )
        self.assertEqual(new.status_code, 200)

    def test_link_is_single_use(self):
        self.request_reset()
        uid, token = self.uid_token_from_email()
        self.assertEqual(self.confirm(uid, token).status_code, 200)
        cache.clear()
        self.assertEqual(self.confirm(uid, token, "outra-senha-forte-3").status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(NEW_PW))

    def test_expired_link_fails(self):
        uid = urlsafe_base64_encode(force_bytes(self.user.pk))
        # Build a genuinely old token (2 hours, past the 1-hour timeout).

        from django.conf import settings as dj_settings

        # Django token timestamps count seconds since 2001-01-01.
        old_timestamp = (
            default_token_generator._num_seconds(default_token_generator._now())
            - 2 * 3600
        )
        token = default_token_generator._make_token_with_timestamp(
            self.user, old_timestamp, dj_settings.SECRET_KEY
        )
        response = self.confirm(uid, token)
        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(OLD_PW))

    def test_weak_password_is_rejected_without_consuming_link(self):
        self.request_reset()
        uid, token = self.uid_token_from_email()
        self.assertEqual(self.confirm(uid, token, "curta").status_code, 400)
        cache.clear()
        self.assertEqual(self.confirm(uid, token).status_code, 200)

    def test_reset_revokes_tokens_and_trusted_devices_but_keeps_mfa(self):
        credential = MfaCredential(user=self.user, is_active=True)
        credential.set_secret(mfa_lib.generate_secret())
        credential.save()
        secret = credential.secret
        MfaTrustedDevice.objects.create(
            credential=credential,
            token_hash=mfa_lib.hash_trusted_device_token("device-token"),
            expires_at="2999-01-01T00:00:00Z",
        )
        Token.objects.create(user=self.user)
        self.request_reset()
        uid, token = self.uid_token_from_email()
        self.assertEqual(self.confirm(uid, token).status_code, 200)
        self.assertFalse(Token.objects.filter(user=self.user).exists())
        self.assertFalse(MfaTrustedDevice.objects.filter(credential=credential).exists())
        credential.refresh_from_db()
        self.assertTrue(credential.is_active)
        # MFA is still required with the new password...
        blocked = self.client.post(
            reverse("login"),
            {"identifier": "luna", "password": NEW_PW},
            format="json",
        )
        self.assertEqual(blocked.status_code, 401)
        self.assertTrue(blocked.data["mfa_required"])
        # ...and the authenticator code still completes the login.
        cache.clear()
        allowed = self.client.post(
            reverse("login"),
            {
                "identifier": "luna",
                "password": NEW_PW,
                "mfa_code": mfa_lib.totp_code(secret),
            },
            format="json",
        )
        self.assertEqual(allowed.status_code, 200)

    def test_requests_are_throttled(self):
        statuses = [self.request_reset().status_code for _ in range(10)]
        self.assertIn(429, statuses)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    },
)
class SocialAccountPasswordResetTests(TestCase):
    """Reset must recover social-only / password-invalidated accounts."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.user = User.objects.create(username="social", email="social@test.dev")
        self.user.set_unusable_password()
        self.user.save()

    def test_reset_defines_password_for_social_only_account(self):
        known = self.client.post(
            reverse("password-reset"), {"email": "social@test.dev"}, format="json"
        )
        self.assertEqual(known.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["social@test.dev"])
        match = re.search(r"/redefinir-senha/([^/]+)/([^/\s]+)/", mail.outbox[0].body)
        response = self.client.post(
            reverse("password-reset-confirm"),
            {"uid": match.group(1), "token": match.group(2), "password": NEW_PW},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.has_usable_password())
        cache.clear()
        login = self.client.post(
            reverse("login"),
            {"identifier": "social@test.dev", "password": NEW_PW},
            format="json",
        )
        self.assertEqual(login.status_code, 200)
        # Link stays single-use after defining the password.
        cache.clear()
        again = self.client.post(
            reverse("password-reset-confirm"),
            {"uid": match.group(1), "token": match.group(2), "password": OLD_PW},
            format="json",
        )
        self.assertEqual(again.status_code, 400)

    def test_generic_response_identical_for_social_and_unknown(self):
        known = self.client.post(
            reverse("password-reset"), {"email": "social@test.dev"}, format="json"
        )
        mail.outbox.clear()
        cache.clear()
        unknown = self.client.post(
            reverse("password-reset"), {"email": "ninguem@test.dev"}, format="json"
        )
        self.assertEqual(known.status_code, unknown.status_code)
        self.assertEqual(known.data, unknown.data)
        self.assertEqual(len(mail.outbox), 0)

    def test_reset_keeps_mfa_active_for_social_account(self):
        credential = MfaCredential(user=self.user, is_active=True)
        credential.set_secret(mfa_lib.generate_secret())
        credential.save()
        self.client.post(
            reverse("password-reset"), {"email": "social@test.dev"}, format="json"
        )
        match = re.search(r"/redefinir-senha/([^/]+)/([^/\s]+)/", mail.outbox[0].body)
        response = self.client.post(
            reverse("password-reset-confirm"),
            {"uid": match.group(1), "token": match.group(2), "password": NEW_PW},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        credential.refresh_from_db()
        self.assertTrue(credential.is_active)
