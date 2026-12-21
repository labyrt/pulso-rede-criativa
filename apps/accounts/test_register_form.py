"""Regression tests for the public signup report (21/12/2026).

A visitor filled display name with spaces, a long letters-only username
(typed with the leading "@" the placeholder suggests), a valid e-mail and
a strong password, and the form came back blank with no validation
message. Locally reproduced causes:

- "@username" was rejected by validate_username (400), while the
  placeholder invites typing the @.
- Duplicate e-mail/username in a different case slipped past the
  case-sensitive UniqueValidator, was normalized in validate_<field>,
  and died as an IntegrityError (500) instead of a 400 with a message.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

User = get_user_model()

VALID = {
    "display_name": "Joao da Silva Teste",
    "username": "joaodasilvateste",
    "email": "joao.teste@exemplo.com",
    "password": "SenhaForte!2026xyz",
}


def details(response):
    return response.data["error"]["details"]


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    },
)
class RegisterFormTests(TestCase):
    def setUp(self):
        # Auth endpoints are throttled; isolate from other tests' requests.
        from django.core.cache import cache

        cache.clear()
        self.client = APIClient()

    def register(self, **overrides):
        return self.client.post(
            reverse("register"), {**VALID, **overrides}, format="json"
        )

    def test_register_reported_format_works(self):
        response = self.register()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["username"], "joaodasilvateste")
        self.assertEqual(response.data["display_name"], "Joao da Silva Teste")
        self.assertIn("_auth_user_id", self.client.session)

    def test_register_accepts_leading_at_in_username(self):
        response = self.register(username="@joaodasilvateste")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["username"], "joaodasilvateste")

    def test_register_invalid_username_returns_portuguese_field_error(self):
        response = self.register(username="joao da silva")
        self.assertEqual(response.status_code, 400)
        self.assertIn("username", details(response))
        self.assertIn("letras, números", str(details(response)["username"][0]))

    def test_register_duplicate_email_other_case_is_400_not_500(self):
        User.objects.create_user(
            username="existente", email="joao.teste@exemplo.com", password="OutraSenha!2026"
        )
        response = self.register(email="JOAO.TESTE@exemplo.com")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(details(response)["email"], ["Este e-mail já está em uso."])

    def test_register_duplicate_username_other_case_is_400_not_500(self):
        User.objects.create_user(
            username="joaodasilvateste", email="outro@exemplo.com", password="OutraSenha!2026"
        )
        response = self.register(username="JoaoDaSilvaTeste", email="novo@exemplo.com")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            details(response)["username"], ["Este nome de usuário já está em uso."]
        )

    def test_register_common_password_returns_portuguese_field_error(self):
        response = self.register(password="1234567890")
        self.assertEqual(response.status_code, 400)
        self.assertIn("password", details(response))
        self.assertTrue(
            any("comum" in msg or "numérica" in msg for msg in details(response)["password"])
        )

    def test_register_invalid_email_returns_field_error(self):
        response = self.register(email="nao-e-email")
        self.assertEqual(response.status_code, 400)
        self.assertIn("email", details(response))

    def test_register_page_has_field_error_slots(self):
        response = self.client.get("/criar-conta/")
        self.assertEqual(response.status_code, 200)
        for field in ("display_name", "username", "email", "password"):
            self.assertContains(response, f'data-field-error="{field}"')
