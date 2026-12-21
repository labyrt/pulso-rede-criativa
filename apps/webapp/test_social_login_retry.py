from types import SimpleNamespace

from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.accounts.adapters import PulsoSocialAccountAdapter


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class AuthPageSessionTests(TestCase):
    def test_auth_page_establishes_session_cookie_before_oauth_post(self):
        client = Client()
        response = client.get("/entrar/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertTrue(client.session.session_key)


@override_settings(
    SOCIALACCOUNT_PROVIDERS={
        "github": {"APPS": [{"client_id": "id", "secret": "secret"}]}
    }
)
class SocialErrorPageTests(SimpleTestCase):
    def test_adapter_adds_retry_context_without_secrets(self):
        adapter = PulsoSocialAccountAdapter()
        request = SimpleNamespace(
            GET={"state": "sensitive", "code": "sensitive"},
            COOKIES={},
        )
        context = {}
        with self.assertLogs("pulso.oauth", level="WARNING") as logs:
            adapter.on_authentication_error(
                request,
                SimpleNamespace(id="github"),
                error="unknown",
                extra_context=context,
            )
        self.assertEqual(context["provider_label"], "GitHub")
        self.assertEqual(context["retry_url"], reverse("github_login"))
        self.assertNotIn("sensitive", "\n".join(logs.output))
        self.assertIn("reason=state_not_found", "\n".join(logs.output))
