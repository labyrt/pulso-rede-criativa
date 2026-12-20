"""Periodic MFA housekeeping.

Usage: python manage.py cleanup_mfa [--audit-days 365]

Deletes expired pending setups, expired remembered devices, recovery
codes used more than 30 days ago and audit events older than --audit-days.
Safe to run repeatedly (e.g. from cron/scheduler).
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.accounts.models import (
    MfaCredential,
    MfaRecoveryCode,
    MfaSecurityEvent,
    MfaTrustedDevice,
)


class Command(BaseCommand):
    help = "Limpa setups de MFA expirados, dispositivos vencidos e registros antigos."

    def add_arguments(self, parser):
        parser.add_argument("--audit-days", type=int, default=365)

    def handle(self, *args, **options):
        now = timezone.now()
        pending, _ = MfaCredential.objects.filter(
            is_active=False, setup_expires_at__isnull=False, setup_expires_at__lte=now
        ).delete()
        devices, _ = MfaTrustedDevice.objects.filter(expires_at__lte=now).delete()
        used_codes, _ = MfaRecoveryCode.objects.filter(
            used_at__isnull=False, used_at__lte=now - timedelta(days=30)
        ).delete()
        audit, _ = MfaSecurityEvent.objects.filter(
            created_at__lte=now - timedelta(days=max(options["audit_days"], 1))
        ).delete()
        self.stdout.write(
            self.style.SUCCESS(
                f"Limpeza MFA: {pending} setup(s) expirado(s), {devices} dispositivo(s) "
                f"vencido(s), {used_codes} código(s) usado(s) antigo(s), "
                f"{audit} evento(s) de auditoria antigo(s) removidos."
            )
        )
