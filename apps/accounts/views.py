from datetime import timedelta
from io import BytesIO

import qrcode
import qrcode.image.svg
from django.contrib.auth import authenticate, login, logout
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
from .models import Block, Follow, MfaCredential, MfaRecoveryCode, Profile, User
from .serializers import ProfileUpdateSerializer, PublicProfileSerializer, RegisterSerializer, UserSummarySerializer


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
            username = User.objects.filter(email__iexact=identifier).values_list("username", flat=True).first()
        else:
            username = identifier.lower()
        user = authenticate(request, username=username, password=password)
        if not user or not user.is_active:
            return Response({"detail": "Credenciais inválidas."}, status=status.HTTP_400_BAD_REQUEST)
        credential = active_mfa_credential(user)
        if credential is not None:
            code = str(request.data.get("mfa_code", "")).strip()
            if not code:
                return Response(
                    {"detail": "Informe o código do aplicativo autenticador.", "mfa_required": True},
                    status=status.HTTP_401_UNAUTHORIZED,
                )
            if not verify_mfa_code(credential, code):
                return Response(
                    {"detail": "Código de verificação inválido.", "mfa_required": True},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        login(request, user)
        if credential is not None:
            request.session[mfa_lib.SESSION_VERIFIED_KEY] = user.pk
        return Response(PublicProfileSerializer(user.profile, context={"request": request}).data)


class TokenLoginView(APIView):
    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        token, _ = Token.objects.get_or_create(user=request.user)
        return Response({"token": token.key})


class LogoutView(APIView):
    def post(self, request):
        logout(request)
        return Response(status=status.HTTP_204_NO_CONTENT)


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
    credential = MfaCredential.objects.filter(user=user, is_active=True).first()
    return credential


def verify_mfa_code(credential, code):
    """Verify a TOTP or single-use recovery code, with lockout on failures."""
    now = timezone.now()
    if credential.locked_until and credential.locked_until > now:
        return False
    counter = mfa_lib.verify_totp(
        credential.secret, code, last_used_counter=credential.last_used_counter
    )
    ok = counter is not None
    if ok:
        credential.last_used_counter = counter
    else:
        recovery = credential.recovery_codes.filter(
            code_hash=mfa_lib.hash_recovery_code(credential.user_id, code),
            used_at__isnull=True,
        ).first()
        if recovery is not None:
            recovery.used_at = now
            recovery.save(update_fields=["used_at"])
            ok = True
    if ok:
        credential.failed_attempts = 0
        credential.locked_until = None
    else:
        credential.failed_attempts += 1
        if credential.failed_attempts >= mfa_lib.MAX_FAILED_ATTEMPTS:
            credential.locked_until = now + timedelta(seconds=mfa_lib.LOCKOUT_SECONDS)
            credential.failed_attempts = 0
    credential.save(update_fields=["last_used_counter", "failed_attempts", "locked_until", "updated_at"])
    return ok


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
        secret = mfa_lib.generate_secret()
        if credential is None:
            credential = MfaCredential(user=request.user)
        credential.set_secret(secret)
        credential.is_active = False
        credential.confirmed_at = None
        credential.last_used_counter = -1
        credential.failed_attempts = 0
        credential.locked_until = None
        credential.save()
        credential.recovery_codes.all().delete()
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
        counter = mfa_lib.verify_totp(
            credential.secret,
            str(request.data.get("code", "")),
            last_used_counter=credential.last_used_counter,
        )
        if counter is None:
            return Response({"detail": "Código de verificação inválido."}, status=status.HTTP_400_BAD_REQUEST)
        credential.is_active = True
        credential.confirmed_at = timezone.now()
        credential.last_used_counter = counter
        credential.failed_attempts = 0
        credential.locked_until = None
        credential.save()
        codes = mfa_lib.generate_recovery_codes()
        MfaRecoveryCode.objects.bulk_create(
            [
                MfaRecoveryCode(
                    credential=credential,
                    code_hash=mfa_lib.hash_recovery_code(request.user.pk, code),
                )
                for code in codes
            ]
        )
        # Tokens issued before MFA must not become a way around it.
        Token.objects.filter(user=request.user).delete()
        request.session[mfa_lib.SESSION_VERIFIED_KEY] = request.user.pk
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
        if not verify_mfa_code(credential, str(request.data.get("code", ""))):
            return Response(
                {"detail": "Código de verificação inválido.", "mfa_required": True},
                status=status.HTTP_400_BAD_REQUEST,
            )
        request.session[mfa_lib.SESSION_VERIFIED_KEY] = request.user.pk
        return Response(mfa_status_payload(request))


@method_decorator(csrf_protect, name="dispatch")
class MfaDisableView(APIView):
    throttle_classes = [AuthRateThrottle]

    def post(self, request):
        credential = active_mfa_credential(request.user)
        if credential is None:
            return Response({"detail": "O MFA não está ativo nesta conta."}, status=status.HTTP_400_BAD_REQUEST)
        if not request.user.check_password(str(request.data.get("password", ""))):
            return Response({"detail": "Credenciais inválidas."}, status=status.HTTP_400_BAD_REQUEST)
        if not verify_mfa_code(credential, str(request.data.get("code", ""))):
            return Response({"detail": "Código de verificação inválido."}, status=status.HTTP_400_BAD_REQUEST)
        credential.delete()
        Token.objects.filter(user=request.user).delete()
        request.session.pop(mfa_lib.SESSION_VERIFIED_KEY, None)
        return Response(mfa_status_payload(request))
