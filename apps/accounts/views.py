import logging
from datetime import timedelta
from io import BytesIO

import qrcode
import qrcode.image.svg
from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.db import transaction
from django.utils import timezone
from django.db.models import Q
from django.http import Http404
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from rest_framework import generics, permissions, status
from rest_framework.authtoken.models import Token
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.social.models import Notification
from apps.webapp.throttles import AuthRateThrottle

from .media_serializers import ProfileMediaUpdateSerializer
from . import mfa as mfa_lib
from .models import Block, Follow, MfaCredential, MfaRecoveryCode, MfaTrustedDevice, Profile, User
from .serializers import ProfileUpdateSerializer, PublicProfileSerializer, RegisterSerializer, UserSummarySerializer

logger = logging.getLogger("pulso.accounts")


def blocked_user_ids(user):
    blocked = Block.objects.filter(blocker=user).values_list("blocked_id", flat=True)
    blocked_by = Block.objects.filter(blocked=user).values_list("blocker_id", flat=True)
    return blocked, blocked_by


def visible_people_for(user):
    blocked, blocked_by = blocked_user_ids(user)
    return (
        User.objects.select_related("profile")
        .filter(
            is_active=True,
            is_staff=False,
            is_superuser=False,
            profile__is_hidden=False,
        )
        .exclude(pk=user.pk)
        .exclude(pk__in=blocked)
        .exclude(pk__in=blocked_by)
    )


@method_decorator(csrf_protect, name="dispatch")
class RegisterView(generics.CreateAPIView):
    serializer_class = RegisterSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [AuthRateThrottle]

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        user = User.objects.get(username=response.data["username"])
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        return Response(PublicProfileSerializer(user.profile, context={"request": request}).data, status=status.HTTP_201_CREATED)


@method_decorator(csrf_protect, name="dispatch")
class LoginView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        identifier = request.data.get("identifier", "").strip()
        password = request.data.get("password", "")
        if "@" in identifier:
            # Case-variant duplicate accounts may exist from before e-mail
            # normalization (e.g. an original e-mail account plus a social
            # one). Try every active match, usable-password accounts first,
            # instead of an unordered .first() that could pick the social
            # duplicate and reject the correct password.
            candidates = list(
                User.objects.filter(email__iexact=identifier, is_active=True)
                .order_by("date_joined", "pk")
                .values_list("username", "password")
            )
            candidates.sort(
                key=lambda item: item[1].startswith("!") or not item[1]
            )
            usernames = [username for username, _ in candidates]
        else:
            usernames = [identifier.lower()]
        user = None
        for username in usernames:
            user = authenticate(request, username=username, password=password)
            if user is not None:
                break
        if not user or not user.is_active:
            return Response({"detail": "Credenciais inválidas."}, status=status.HTTP_400_BAD_REQUEST)
        credential = active_mfa_credential(user)
        remember_token = None
        if credential is not None:
            code = str(request.data.get("mfa_code", "")).strip()
            trusted = None
            if not code:
                trusted = mfa_lib.trusted_device_for(
                    user, request.COOKIES.get(mfa_lib.TRUSTED_DEVICE_COOKIE)
                )
            if not code and trusted is None:
                return Response(
                    {"detail": "Informe o código do aplicativo autenticador.", "mfa_required": True},
                    status=status.HTTP_401_UNAUTHORIZED,
                )
            if trusted is not None:
                mfa_lib.record_security_event(user, "mfa_trusted_device_login", request)
            elif not verify_mfa_code(credential, code, request=request):
                return Response(
                    {"detail": "Código de verificação inválido.", "mfa_required": True},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            elif truthy(request.data.get("remember_device")):
                remember_token = mfa_lib.create_trusted_device(credential)
                mfa_lib.record_security_event(user, "mfa_trusted_device_created", request)
        login(request, user)
        if credential is not None:
            request.session[mfa_lib.SESSION_VERIFIED_KEY] = user.pk
        cache_mfa_session_state(request, user, active=credential is not None)
        response = Response(PublicProfileSerializer(user.profile, context={"request": request}).data)
        if remember_token:
            set_trusted_device_cookie(request, response, remember_token)
        return response


class TokenLoginView(APIView):
    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        token, _ = Token.objects.get_or_create(user=request.user)
        return Response({"token": token.key})


class LogoutView(APIView):
    def post(self, request):
        logout(request)
        return Response(status=status.HTTP_204_NO_CONTENT)


PASSWORD_RESET_GENERIC_DETAIL = (
    "Se houver uma conta com esse e-mail, enviamos um link para redefinir a senha. "
    "Confira sua caixa de entrada e também a pasta de spam."
)


@method_decorator(csrf_protect, name="dispatch")
class PasswordResetRequestView(APIView):
    """Start "esqueci minha senha" without revealing whether the e-mail exists."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        email = str(request.data.get("email", "")).strip()
        candidates = (
            list(
                User.objects.filter(email__iexact=email, is_active=True).order_by(
                    "date_joined", "pk"
                )
            )
            if email
            else []
        )
        # Prefer the original e-mail account (usable password), then the
        # oldest. Accounts without a usable password (social-only, or a
        # password invalidated by an old social-linking bug) must still be
        # recoverable: the link goes only to the registered e-mail, the
        # token is single-use, and confirming defines a new usable
        # password without disabling MFA.
        candidates.sort(key=lambda u: not u.has_usable_password())
        user = candidates[0] if candidates else None
        if user is not None and user.email:
            uid = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            reset_url = request.build_absolute_uri(f"/redefinir-senha/{uid}/{token}/")
            context = {
                "user": user,
                "reset_url": reset_url,
                "timeout_hours": max(1, round(settings.PASSWORD_RESET_TIMEOUT / 3600)),
            }
            subject = render_to_string(
                "webapp/email/password_reset_subject.txt", context
            ).strip()
            body = render_to_string("webapp/email/password_reset.txt", context)
            try:
                send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [user.email])
            except Exception:  # never leak delivery/account details to the caller
                logger.exception("Falha ao enviar e-mail de redefinição de senha")
            mfa_lib.record_security_event(user, "password_reset_requested", request)
        # Identical response whether or not the account exists.
        return Response({"detail": PASSWORD_RESET_GENERIC_DETAIL})


@method_decorator(csrf_protect, name="dispatch")
class PasswordResetConfirmView(APIView):
    """Finish the reset. The Django token expires quickly and is single-use
    because it is derived from the current password hash."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        uid = str(request.data.get("uid", ""))
        token = str(request.data.get("token", ""))
        new_pw = str(request.data.get("password", ""))
        try:
            user_id = force_str(urlsafe_base64_decode(uid))
            user = User.objects.get(pk=user_id, is_active=True)
        except (TypeError, ValueError, OverflowError, User.DoesNotExist):
            user = None
        if user is None or not default_token_generator.check_token(user, token):
            return Response(
                {"detail": "Este link é inválido ou expirou. Solicite um novo link."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            validate_password(new_pw, user=user)
        except ValidationError as exc:
            return Response(
                {"detail": " ".join(exc.messages)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            user.set_password(new_pw)
            user.save(update_fields=["password"])
            # Coherent with MFA hardening: a password reset revokes API tokens
            # and remembered devices. Existing sessions die on their own
            # because Django binds them to the password hash. MFA stays on.
            Token.objects.filter(user=user).delete()
            MfaTrustedDevice.objects.filter(credential__user=user).delete()
        mfa_lib.record_security_event(user, "password_reset_completed", request)
        return Response(
            {"detail": "Senha redefinida. Entre com a nova senha."}
        )


class MeView(APIView):
    def get(self, request):
        return Response(PublicProfileSerializer(request.user.profile, context={"request": request}).data)

    def patch(self, request):
        has_media = any(field in request.FILES for field in ("avatar_upload", "cover_upload"))
        serializer_class = ProfileMediaUpdateSerializer if has_media else ProfileUpdateSerializer
        serializer = serializer_class(request.user.profile, data=request.data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(PublicProfileSerializer(request.user.profile, context={"request": request}).data)


class ProfileView(generics.RetrieveAPIView):
    serializer_class = PublicProfileSerializer
    lookup_field = "user__username"
    lookup_url_kwarg = "username"

    def get_queryset(self):
        profiles = Profile.objects.select_related("user").filter(user__is_active=True)
        if self.request.user.is_authenticated:
            public_profile = Q(
                is_hidden=False,
                user__is_staff=False,
                user__is_superuser=False,
            )
            profiles = profiles.filter(public_profile | Q(user=self.request.user))
            blocked_by = Block.objects.filter(blocked=self.request.user).values_list("blocker_id", flat=True)
            return profiles.exclude(user_id__in=blocked_by)
        return profiles.filter(
            is_hidden=False,
            user__is_staff=False,
            user__is_superuser=False,
        )


class DiscoverCreatorsView(generics.ListAPIView):
    serializer_class = UserSummarySerializer
    search_fields = ["username", "profile__display_name", "profile__specialty", "profile__bio"]

    def get_queryset(self):
        return visible_people_for(self.request.user).order_by("?")


class FollowView(APIView):
    def post(self, request, username):
        target = generics.get_object_or_404(
            User.objects.select_related("profile"),
            username=username,
            is_active=True,
            is_staff=False,
            is_superuser=False,
            profile__is_hidden=False,
        )
        if target == request.user:
            return Response({"detail": "Você não pode seguir a si mesma."}, status=status.HTTP_400_BAD_REQUEST)
        if Block.objects.filter(Q(blocker=request.user, blocked=target) | Q(blocker=target, blocked=request.user)).exists():
            return Response({"detail": "Esta conexão não está disponível."}, status=status.HTTP_403_FORBIDDEN)
        follow, created = Follow.objects.get_or_create(follower=request.user, following=target)
        if created:
            Notification.objects.create(recipient=target, actor=request.user, kind=Notification.Kind.FOLLOW)
        else:
            follow.delete()
        followers_count = (
            target.follower_links.filter(
                follower__profile__is_hidden=False,
                follower__is_staff=False,
                follower__is_superuser=False,
            ).count()
        )
        return Response({"following": created, "followers_count": followers_count})


class ConnectionsView(generics.ListAPIView):
    serializer_class = UserSummarySerializer

    def get_queryset(self):
        user = generics.get_object_or_404(
            User.objects.select_related("profile"),
            username=self.kwargs["username"],
            is_active=True,
        )
        if (
            (user.profile.is_hidden or user.is_staff or user.is_superuser)
            and user != self.request.user
        ):
            raise Http404
        if Block.objects.filter(blocker=user, blocked=self.request.user).exists():
            raise Http404

        kind = self.kwargs["kind"]
        if kind == "followers":
            ids = user.follower_links.values_list("follower_id", flat=True)
        elif kind == "following":
            ids = user.following_links.values_list("following_id", flat=True)
        else:
            raise Http404

        blocked, blocked_by = blocked_user_ids(self.request.user)
        return (
            User.objects.select_related("profile")
            .filter(
                pk__in=ids,
                is_active=True,
                is_staff=False,
                is_superuser=False,
                profile__is_hidden=False,
            )
            .exclude(pk__in=blocked)
            .exclude(pk__in=blocked_by)
            .order_by("profile__display_name", "username")
        )


class BlockView(APIView):
    def post(self, request, username):
        target = generics.get_object_or_404(User, username=username, is_active=True)
        if target == request.user:
            return Response({"detail": "Ação inválida."}, status=status.HTTP_400_BAD_REQUEST)
        block, created = Block.objects.get_or_create(blocker=request.user, blocked=target)
        if created:
            Follow.objects.filter(Q(follower=request.user, following=target) | Q(follower=target, following=request.user)).delete()
        else:
            block.delete()
        return Response({"blocked": created})


def active_mfa_credential(user):
    return MfaCredential.objects.filter(user=user, is_active=True).first()


def truthy(value):
    return value is True or str(value).strip().lower() in {"1", "true", "on", "yes", "sim"}


def cache_mfa_session_state(request, user, *, active):
    """Cache the MFA-active answer in the session for the middleware gate."""
    import time as _time

    request.session[mfa_lib.SESSION_STATE_KEY] = {
        "user_id": user.pk,
        "active": bool(active),
        "checked_at": int(_time.time()),
    }


def set_trusted_device_cookie(request, response, raw_token):
    response.set_cookie(
        mfa_lib.TRUSTED_DEVICE_COOKIE,
        raw_token,
        max_age=mfa_lib.TRUSTED_DEVICE_DAYS * 24 * 60 * 60,
        httponly=True,
        secure=not settings.DEBUG,
        samesite="Lax",
        path="/",
    )


def clear_trusted_device_cookie(response):
    response.delete_cookie(mfa_lib.TRUSTED_DEVICE_COOKIE, path="/", samesite="Lax")


def _register_mfa_failure(credential, now):
    credential.failed_attempts += 1
    locked = credential.failed_attempts >= mfa_lib.MAX_FAILED_ATTEMPTS
    if locked:
        credential.locked_until = now + timedelta(seconds=mfa_lib.LOCKOUT_SECONDS)
        credential.failed_attempts = 0
    return locked


def verify_mfa_code(credential, code, request=None):
    """Verify a TOTP or single-use recovery code, with lockout on failures.

    Runs under a row lock so concurrent requests cannot replay a code or
    race past the lockout counter; recovery codes are consumed with a
    conditional update for the same reason.
    """
    now = timezone.now()
    with transaction.atomic():
        locked_credential = (
            MfaCredential.objects.select_for_update().filter(pk=credential.pk).first()
        )
        if locked_credential is None or not locked_credential.is_active:
            return False
        credential = locked_credential
        if credential.locked_until and credential.locked_until > now:
            mfa_lib.record_security_event(credential.user, "mfa_verify_locked", request)
            return False
        counter = mfa_lib.verify_totp(
            credential.secret, code, last_used_counter=credential.last_used_counter
        )
        ok = counter is not None
        used_recovery = False
        if ok:
            credential.last_used_counter = counter
        else:
            consumed = credential.recovery_codes.filter(
                code_hash=mfa_lib.hash_recovery_code(credential.user_id, code),
                used_at__isnull=True,
            ).update(used_at=now)
            ok = consumed == 1
            used_recovery = ok
        locked_now = False
        if ok:
            credential.failed_attempts = 0
            credential.locked_until = None
        else:
            locked_now = _register_mfa_failure(credential, now)
        credential.save(
            update_fields=["last_used_counter", "failed_attempts", "locked_until", "updated_at"]
        )
    if ok:
        mfa_lib.record_security_event(
            credential.user,
            "mfa_recovery_code_used" if used_recovery else "mfa_verify_success",
            request,
        )
    else:
        mfa_lib.record_security_event(credential.user, "mfa_verify_failure", request)
        if locked_now:
            mfa_lib.record_security_event(credential.user, "mfa_locked_out", request)
    return ok


def require_password_and_code(request, credential):
    """Gate for sensitive MFA operations. Returns an error Response or None.

    Wrong passwords also count toward the MFA lockout so a hijacked session
    cannot brute-force either factor through these endpoints.
    """
    if credential.locked_until and credential.locked_until > timezone.now():
        return Response(
            {"detail": "Muitas tentativas. Aguarde alguns minutos e tente novamente."},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )
    if request.user.has_usable_password() and not request.user.check_password(
        str(request.data.get("password", ""))
    ):
        with transaction.atomic():
            locked_credential = (
                MfaCredential.objects.select_for_update().filter(pk=credential.pk).first()
            )
            if locked_credential is not None:
                _register_mfa_failure(locked_credential, timezone.now())
                locked_credential.save(
                    update_fields=["failed_attempts", "locked_until", "updated_at"]
                )
        mfa_lib.record_security_event(request.user, "mfa_sensitive_wrong_password", request)
        return Response({"detail": "Credenciais inválidas."}, status=status.HTTP_400_BAD_REQUEST)
    if not verify_mfa_code(credential, str(request.data.get("code", "")), request=request):
        return Response(
            {"detail": "Código de verificação inválido."}, status=status.HTTP_400_BAD_REQUEST
        )
    return None


def issue_recovery_codes(credential, user):
    codes = mfa_lib.generate_recovery_codes()
    MfaRecoveryCode.objects.bulk_create(
        [
            MfaRecoveryCode(
                credential=credential,
                code_hash=mfa_lib.hash_recovery_code(user.pk, code),
            )
            for code in codes
        ]
    )
    return codes


def mfa_status_payload(request):
    credential = MfaCredential.objects.filter(user=request.user).first()
    return {
        "enabled": bool(credential and credential.is_active),
        "pending": bool(credential and not credential.is_active),
        "recovery_codes_remaining": (
            credential.recovery_codes.filter(used_at__isnull=True).count()
            if credential and credential.is_active
            else 0
        ),
        "trusted_devices": (
            credential.trusted_devices.filter(expires_at__gt=timezone.now()).count()
            if credential and credential.is_active
            else 0
        ),
        "pending_verification": bool(
            credential
            and credential.is_active
            and request.session.get(mfa_lib.SESSION_VERIFIED_KEY) != request.user.pk
        ),
    }


@method_decorator(csrf_protect, name="dispatch")
class MfaStatusView(APIView):
    def get(self, request):
        return Response(mfa_status_payload(request))


@method_decorator(csrf_protect, name="dispatch")
class MfaSetupView(APIView):
    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        credential = MfaCredential.objects.filter(user=request.user).first()
        if credential and credential.is_active:
            return Response({"detail": "O MFA já está ativo nesta conta."}, status=status.HTTP_400_BAD_REQUEST)
        # A hijacked session must not be able to enrol its own authenticator.
        if request.user.has_usable_password() and not request.user.check_password(
            str(request.data.get("password", ""))
        ):
            mfa_lib.record_security_event(request.user, "mfa_setup_wrong_password", request)
            return Response({"detail": "Credenciais inválidas."}, status=status.HTTP_400_BAD_REQUEST)
        secret = mfa_lib.generate_secret()
        if credential is None:
            credential = MfaCredential(user=request.user)
        credential.set_secret(secret)
        credential.is_active = False
        credential.confirmed_at = None
        credential.last_used_counter = -1
        credential.failed_attempts = 0
        credential.locked_until = None
        credential.setup_expires_at = timezone.now() + timedelta(
            seconds=mfa_lib.SETUP_TTL_SECONDS
        )
        credential.save()
        credential.recovery_codes.all().delete()
        credential.trusted_devices.all().delete()
        mfa_lib.record_security_event(request.user, "mfa_setup_started", request)
        uri = mfa_lib.provisioning_uri(secret, request.user.username)
        buffer = BytesIO()
        qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2).save(buffer)
        return Response(
            {
                "otpauth_url": uri,
                "secret": secret,
                "qr_svg": buffer.getvalue().decode(),
            }
        )


@method_decorator(csrf_protect, name="dispatch")
class MfaConfirmView(APIView):
    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        credential = MfaCredential.objects.filter(user=request.user, is_active=False).first()
        if credential is None:
            return Response({"detail": "Nenhuma configuração de MFA pendente."}, status=status.HTTP_400_BAD_REQUEST)
        now = timezone.now()
        if credential.setup_expires_at and credential.setup_expires_at <= now:
            credential.delete()
            mfa_lib.record_security_event(request.user, "mfa_setup_expired", request)
            return Response(
                {"detail": "A configuração expirou. Comece a ativação novamente."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if credential.locked_until and credential.locked_until > now:
            return Response(
                {"detail": "Muitas tentativas. Aguarde alguns minutos e tente novamente."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        counter = mfa_lib.verify_totp(
            credential.secret,
            str(request.data.get("code", "")),
            last_used_counter=credential.last_used_counter,
        )
        if counter is None:
            with transaction.atomic():
                locked_credential = (
                    MfaCredential.objects.select_for_update().filter(pk=credential.pk).first()
                )
                if locked_credential is not None:
                    _register_mfa_failure(locked_credential, now)
                    locked_credential.save(
                        update_fields=["failed_attempts", "locked_until", "updated_at"]
                    )
            mfa_lib.record_security_event(request.user, "mfa_confirm_failure", request)
            return Response({"detail": "Código de verificação inválido."}, status=status.HTTP_400_BAD_REQUEST)
        credential.is_active = True
        credential.confirmed_at = now
        credential.last_used_counter = counter
        credential.failed_attempts = 0
        credential.locked_until = None
        credential.setup_expires_at = None
        credential.save()
        codes = issue_recovery_codes(credential, request.user)
        # Tokens issued before MFA must not become a way around it.
        Token.objects.filter(user=request.user).delete()
        request.session[mfa_lib.SESSION_VERIFIED_KEY] = request.user.pk
        cache_mfa_session_state(request, request.user, active=True)
        mfa_lib.record_security_event(request.user, "mfa_enabled", request)
        payload = mfa_status_payload(request)
        payload["recovery_codes"] = codes
        return Response(payload)


@method_decorator(csrf_protect, name="dispatch")
class MfaVerifyView(APIView):
    """Second step for sessions created by social/native/allauth login."""

    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        credential = active_mfa_credential(request.user)
        if credential is None:
            return Response(mfa_status_payload(request))
        if not verify_mfa_code(credential, str(request.data.get("code", "")), request=request):
            return Response(
                {"detail": "Código de verificação inválido.", "mfa_required": True},
                status=status.HTTP_400_BAD_REQUEST,
            )
        request.session[mfa_lib.SESSION_VERIFIED_KEY] = request.user.pk
        cache_mfa_session_state(request, request.user, active=True)
        response = Response(mfa_status_payload(request))
        if truthy(request.data.get("remember_device")):
            raw = mfa_lib.create_trusted_device(credential)
            mfa_lib.record_security_event(request.user, "mfa_trusted_device_created", request)
            set_trusted_device_cookie(request, response, raw)
        return response


@method_decorator(csrf_protect, name="dispatch")
class MfaDisableView(APIView):
    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        credential = active_mfa_credential(request.user)
        if credential is None:
            return Response({"detail": "O MFA não está ativo nesta conta."}, status=status.HTTP_400_BAD_REQUEST)
        error = require_password_and_code(request, credential)
        if error is not None:
            return error
        credential.delete()  # cascades to recovery codes and trusted devices
        Token.objects.filter(user=request.user).delete()
        request.session.pop(mfa_lib.SESSION_VERIFIED_KEY, None)
        cache_mfa_session_state(request, request.user, active=False)
        mfa_lib.record_security_event(request.user, "mfa_disabled", request)
        response = Response(mfa_status_payload(request))
        clear_trusted_device_cookie(response)
        return response


@method_decorator(csrf_protect, name="dispatch")
class MfaRecoveryRegenerateView(APIView):
    """Replace all recovery codes; the old set stops working immediately."""

    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        credential = active_mfa_credential(request.user)
        if credential is None:
            return Response({"detail": "O MFA não está ativo nesta conta."}, status=status.HTTP_400_BAD_REQUEST)
        error = require_password_and_code(request, credential)
        if error is not None:
            return error
        with transaction.atomic():
            credential.recovery_codes.all().delete()
            codes = issue_recovery_codes(credential, request.user)
        mfa_lib.record_security_event(request.user, "mfa_recovery_codes_regenerated", request)
        payload = mfa_status_payload(request)
        payload["recovery_codes"] = codes
        return Response(payload)


@method_decorator(csrf_protect, name="dispatch")
class MfaTrustedDevicesRevokeView(APIView):
    """Forget every remembered device (requires the current password)."""

    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        credential = active_mfa_credential(request.user)
        if credential is None:
            return Response({"detail": "O MFA não está ativo nesta conta."}, status=status.HTTP_400_BAD_REQUEST)
        if request.user.has_usable_password() and not request.user.check_password(
            str(request.data.get("password", ""))
        ):
            mfa_lib.record_security_event(request.user, "mfa_sensitive_wrong_password", request)
            return Response({"detail": "Credenciais inválidas."}, status=status.HTTP_400_BAD_REQUEST)
        deleted, _ = credential.trusted_devices.all().delete()
        mfa_lib.record_security_event(request.user, "mfa_trusted_devices_revoked", request)
        response = Response({**mfa_status_payload(request), "revoked": deleted})
        clear_trusted_device_cookie(response)
        return response
