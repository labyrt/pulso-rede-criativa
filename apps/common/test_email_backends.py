import json
import urllib.error
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.mail import EmailMessage, send_mail
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from apps.common.email_backends import BrevoApiEmailBackend, BrevoEmailError

User = get_user_model()
BREVO_SETTINGS = dict(
    EMAIL_BACKEND="apps.common.email_backends.BrevoApiEmailBackend",
    BREVO_API_KEY="chave-de-teste",
    BREVO_API_TIMEOUT=7,
    DEFAULT_FROM_EMAIL="PULSO <contato@test.dev>",
)


def fake_response(status=201):
    response = MagicMock()
    response.status = status
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    return response


@override_settings(**BREVO_SETTINGS)
class BrevoApiEmailBackendTests(TestCase):
    def test_payload_headers_and_timeout(self):
        with patch(
            "apps.common.email_backends.urllib.request.urlopen",
            return_value=fake_response(),
        ) as urlopen:
            sent = send_mail(
                "Redefinir sua senha no PULSO",
                "Abra https://exemplo.test/redefinir-senha/uid/token/ para continuar.",
                "PULSO <contato@test.dev>",
                ["luna@test.dev"],
            )
        self.assertEqual(sent, 1)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.brevo.com/v3/smtp/email")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.headers["Api-key"], "chave-de-teste")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 7)
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(
            payload["sender"], {"name": "PULSO", "email": "contato@test.dev"}
        )
        self.assertEqual(payload["to"], [{"email": "luna@test.dev"}])
        self.assertEqual(payload["subject"], "Redefinir sua senha no PULSO")
        self.assertIn("/redefinir-senha/uid/token/", payload["textContent"])

    def test_api_error_is_raised_without_leaking_key(self):
        error = urllib.error.HTTPError(
            "https://api.brevo.com/v3/smtp/email", 401, "unauthorized", {}, None
        )
        with patch(
            "apps.common.email_backends.urllib.request.urlopen", side_effect=error
        ):
            with self.assertRaises(BrevoEmailError) as raised:
                send_mail("Assunto", "Corpo", None, ["luna@test.dev"])
        self.assertIn("401", str(raised.exception))
        self.assertNotIn("chave-de-teste", str(raised.exception))

    def test_timeout_is_treated_as_delivery_error(self):
        with patch(
            "apps.common.email_backends.urllib.request.urlopen",
            side_effect=TimeoutError("timed out"),
        ):
            with self.assertRaises(BrevoEmailError):
                send_mail("Assunto", "Corpo", None, ["luna@test.dev"])

    def test_missing_key_fails_without_network(self):
        with override_settings(BREVO_API_KEY=""):
            backend = BrevoApiEmailBackend()
            message = EmailMessage("Assunto", "Corpo", None, ["luna@test.dev"])
            with patch(
                "apps.common.email_backends.urllib.request.urlopen"
            ) as urlopen:
                with self.assertRaises(BrevoEmailError):
                    backend.send_messages([message])
            urlopen.assert_not_called()

    def test_password_reset_stays_generic_when_api_fails(self):
        cache.clear()
        User.objects.create_user(
            username="luna", email="luna@test.dev", password="senha-antiga-forte-1"
        )
        client = APIClient()
        with patch(
            "apps.common.email_backends.urllib.request.urlopen",
            side_effect=urllib.error.URLError("blocked"),
        ):
            known = client.post(
                reverse("password-reset"), {"email": "luna@test.dev"}, format="json"
            )
            unknown = client.post(
                reverse("password-reset"),
                {"email": "ninguem@test.dev"},
                format="json",
            )
        self.assertEqual(known.status_code, 200)
        self.assertEqual(known.data, unknown.data)
        self.assertNotIn("chave-de-teste", str(known.data))
