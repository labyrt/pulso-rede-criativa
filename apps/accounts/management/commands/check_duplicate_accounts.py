"""Read-only diagnosis of duplicate / passwordless accounts.

Usage:
    python manage.py check_duplicate_accounts

Lists e-mails that match more than one account ignoring case (possible
from before e-mail normalization, e.g. an original e-mail account plus a
social-login duplicate) and active accounts without a usable password
that do have social accounts linked. Nothing is changed: merging two
accounts with content (posts, follows, messages) is a manual, audited
operation -- see SECURITY.md, "Contas duplicadas e login social".
"""

from collections import defaultdict

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

User = get_user_model()


class Command(BaseCommand):
    help = "Lista contas duplicadas por e-mail (ignorando caixa) e contas sociais sem senha utilizável. Somente leitura."

    def handle(self, *args, **options):
        by_email = defaultdict(list)
        for user in User.objects.all().order_by("date_joined", "pk"):
            if user.email:
                by_email[user.email.strip().lower()].append(user)

        duplicates = {email: users for email, users in by_email.items() if len(users) > 1}
        if duplicates:
            self.stdout.write("E-mails com mais de uma conta:")
            for email, users in sorted(duplicates.items()):
                self.stdout.write(f"  {email}")
                for user in users:
                    providers = ", ".join(
                        sorted(user.socialaccount_set.values_list("provider", flat=True))
                    ) or "nenhum"
                    self.stdout.write(
                        f"    @{user.username} ativo={user.is_active} "
                        f"senha_utilizavel={user.has_usable_password()} social={providers}"
                    )
        else:
            self.stdout.write("Nenhum e-mail duplicado (ignorando caixa).")

        passwordless_social = [
            user
            for user in User.objects.filter(is_active=True).order_by("date_joined", "pk")
            if not user.has_usable_password() and user.socialaccount_set.exists()
        ]
        if passwordless_social:
            self.stdout.write(
                "Contas ativas só sociais (sem senha utilizável); o "
                "'Esqueci minha senha' define uma senha para elas:"
            )
            for user in passwordless_social:
                providers = ", ".join(
                    sorted(user.socialaccount_set.values_list("provider", flat=True))
                )
                self.stdout.write(f"  @{user.username} <{user.email}> social={providers}")
