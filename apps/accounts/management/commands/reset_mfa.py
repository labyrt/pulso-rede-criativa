"""Assisted MFA recovery for operators.

Usage:
    python manage.py reset_mfa <username>
    python manage.py reset_mfa <username> --yes   # non-interactive

Removes the user's TOTP credential (recovery codes and remembered devices
cascade), revokes API tokens and writes an audit event. This is the
supported path when someone loses both the authenticator and the recovery
codes; identity must be verified out of band before running it.
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from rest_framework.authtoken.models import Token

from apps.accounts import mfa as mfa_lib
from apps.accounts.models import MfaCredential

User = get_user_model()


class Command(BaseCommand):
    help = "Remove o MFA (TOTP) de um usuário após verificação de identidade fora do sistema."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Não pedir confirmação interativa (use só em automação auditada).",
        )

    def handle(self, *args, **options):
        username = options["username"].strip().lower()
        user = User.objects.filter(username__iexact=username).first()
        if user is None:
            raise CommandError(f"Usuário não encontrado: {username}")
        credential = MfaCredential.objects.filter(user=user).first()
        if credential is None:
            self.stdout.write(f"@{user.username} não tem MFA configurado; nada a fazer.")
            return
        state = "ativo" if credential.is_active else "pendente"
        if not options["yes"]:
            self.stdout.write(
                f"Isso remove o MFA {state} de @{user.username} ({user.email}), "
                "apaga códigos de recuperação e dispositivos lembrados e revoga tokens de API."
            )
            typed = input(f"Digite o nome de usuário ({user.username}) para confirmar: ").strip()
            if typed.lower() != user.username.lower():
                raise CommandError("Confirmação não confere; nada foi alterado.")
        credential.delete()
        revoked, _ = Token.objects.filter(user=user).delete()
        mfa_lib.record_security_event(user, "mfa_admin_reset")
        self.stdout.write(
            self.style.SUCCESS(
                f"MFA de @{user.username} removido; {revoked} token(s) de API revogado(s). "
                "Peça para a pessoa entrar e reativar o MFA."
            )
        )
