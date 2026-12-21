from types import SimpleNamespace
from unittest.mock import Mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from .adapters import PulsoSocialAccountAdapter


User = get_user_model()


class SocialLoginBridgeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="luna", email="luna@test.dev", is_active=True)

    def _sociallogin(self, provider, verified=True):
        sociallogin = Mock()
        sociallogin.is_existing = False
        sociallogin.account.provider = provider
        sociallogin.email_addresses = [SimpleNamespace(email=self.user.email, verified=verified)]
        return sociallogin

    def test_verified_github_email_reuses_existing_account(self):
        sociallogin = self._sociallogin("github")

        PulsoSocialAccountAdapter().pre_social_login(Mock(), sociallogin)

        sociallogin.connect.assert_called_once()
        self.assertEqual(sociallogin.connect.call_args.args[1], self.user)

    def test_verified_google_email_reuses_existing_account(self):
        sociallogin = self._sociallogin("google")

        PulsoSocialAccountAdapter().pre_social_login(Mock(), sociallogin)

        sociallogin.connect.assert_called_once()
        self.assertEqual(sociallogin.connect.call_args.args[1], self.user)

    def test_unverified_trusted_email_is_not_linked(self):
        for provider in ("github", "google"):
            with self.subTest(provider=provider):
                sociallogin = self._sociallogin(provider, verified=False)

                PulsoSocialAccountAdapter().pre_social_login(Mock(), sociallogin)

                sociallogin.connect.assert_not_called()

    def test_untrusted_provider_is_not_auto_linked(self):
        sociallogin = self._sociallogin("instagram")

        PulsoSocialAccountAdapter().pre_social_login(Mock(), sociallogin)

        sociallogin.connect.assert_not_called()


class SocialSaveUserPasswordTests(TestCase):
    """Connecting social login must never invalidate an existing password."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.user = User.objects.create_user(
            username="luna", email="luna@test.dev", password="senha-forte-123"
        )

    def _request(self):
        from django.contrib.sessions.backends.db import SessionStore
        from django.test import RequestFactory

        request = RequestFactory().get("/")
        request.session = SessionStore()
        return request

    def _real_sociallogin(self, user, provider="github", uid="12345"):
        from allauth.socialaccount.models import SocialAccount, SocialLogin

        account = SocialAccount(provider=provider, uid=uid, extra_data={"login": "luna"})
        return SocialLogin(user=user, account=account)

    def test_save_user_preserves_existing_password(self):
        from django.test import RequestFactory

        sociallogin = self._real_sociallogin(self.user)
        PulsoSocialAccountAdapter().save_user(self._request(), sociallogin)
        self.user.refresh_from_db()
        self.assertTrue(self.user.has_usable_password())
        self.assertTrue(self.user.check_password("senha-forte-123"))

    def test_email_login_still_works_after_social_link(self):
        from django.test import RequestFactory
        from django.urls import reverse
        from rest_framework.test import APIClient

        sociallogin = self._real_sociallogin(self.user)
        PulsoSocialAccountAdapter().save_user(self._request(), sociallogin)
        response = APIClient().post(
            reverse("login"),
            {"identifier": "luna@test.dev", "password": "senha-forte-123"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def test_new_social_user_has_unusable_password_and_normalized_email(self):
        from django.test import RequestFactory

        new_user = User(username="nova", email="Nova@Test.dev")
        sociallogin = self._real_sociallogin(new_user, uid="999")
        saved = PulsoSocialAccountAdapter().save_user(self._request(), sociallogin)
        self.assertFalse(saved.has_usable_password())
        self.assertEqual(saved.email, "nova@test.dev")

    def test_bridge_prefers_usable_password_among_case_duplicates(self):
        social_dup = User.objects.create(username="luna2", email="LUNA@test.dev")
        social_dup.set_unusable_password()
        social_dup.save()
        sociallogin = Mock()
        sociallogin.is_existing = False
        sociallogin.account.provider = "github"
        sociallogin.email_addresses = [
            SimpleNamespace(email="luna@test.dev", verified=True)
        ]
        PulsoSocialAccountAdapter().pre_social_login(Mock(), sociallogin)
        self.assertEqual(sociallogin.connect.call_args.args[1], self.user)

    def test_email_login_tries_case_duplicate_accounts(self):
        from django.urls import reverse
        from rest_framework.test import APIClient

        dup = User.objects.create(username="luna2", email="LUNA@test.dev")
        dup.set_unusable_password()
        dup.save()
        response = APIClient().post(
            reverse("login"),
            {"identifier": "luna@test.dev", "password": "senha-forte-123"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["username"], "luna")


class CheckDuplicateAccountsCommandTests(TestCase):
    def test_command_reports_case_duplicates_read_only(self):
        from io import StringIO

        from django.core.management import call_command

        User.objects.create_user(
            username="luna", email="luna@test.dev", password="senha-forte-123"
        )
        dup = User.objects.create(username="luna2", email="LUNA@test.dev")
        dup.set_unusable_password()
        dup.save()
        out = StringIO()
        call_command("check_duplicate_accounts", stdout=out)
        text = out.getvalue()
        self.assertIn("luna@test.dev", text)
        self.assertIn("@luna2", text)
        self.assertEqual(User.objects.count(), 2)
