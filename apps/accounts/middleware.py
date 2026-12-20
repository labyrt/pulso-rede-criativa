"""Block session-authenticated access until MFA is verified.

Password login verifies the code before creating the session, but social
(allauth), native handoff and allauth's own login pages create a session
first. This middleware is the safety net for those paths: while MFA is
active and the session has not presented a code, only the verification
step itself (plus logout and the login page) is reachable.

A remembered-device cookie can satisfy the second step for those paths
too. The "MFA active?" answer is cached in the session for a few minutes
so the gate does not query the database on every request; enabling MFA
from another session therefore takes effect within that window at most.

Token-authenticated API requests have no session user and are not gated
here; tokens are revoked when MFA is enabled/disabled or the password
changes, and a token should be treated as a credential equivalent to a
verified session.
"""

import time

from django.http import JsonResponse
from django.shortcuts import redirect

from . import mfa as mfa_lib
from .models import MfaCredential

EXEMPT_PREFIXES = (
    "/api/v1/auth/mfa/status/",
    "/api/v1/auth/mfa/verify/",
    "/api/v1/auth/logout/",
    "/accounts/logout/",
    "/entrar/",
    "/static/",
    "/health/",
    "/manifest.webmanifest",
    "/service-worker.js",
)


def _mfa_active(request, user) -> bool:
    state = request.session.get(mfa_lib.SESSION_STATE_KEY) or {}
    now = int(time.time())
    if (
        state.get("user_id") == user.pk
        and now - int(state.get("checked_at") or 0) < mfa_lib.SESSION_STATE_TTL_SECONDS
    ):
        return bool(state.get("active"))
    active = MfaCredential.objects.filter(user=user, is_active=True).exists()
    request.session[mfa_lib.SESSION_STATE_KEY] = {
        "user_id": user.pk,
        "active": active,
        "checked_at": now,
    }
    return active


class MfaSessionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if (
            user is not None
            and user.is_authenticated
            and request.session.get("_auth_user_id") is not None
            and request.session.get(mfa_lib.SESSION_VERIFIED_KEY) != user.pk
            and not request.path.startswith(EXEMPT_PREFIXES)
            and _mfa_active(request, user)
        ):
            device = mfa_lib.trusted_device_for(
                user, request.COOKIES.get(mfa_lib.TRUSTED_DEVICE_COOKIE)
            )
            if device is not None:
                request.session[mfa_lib.SESSION_VERIFIED_KEY] = user.pk
                mfa_lib.record_security_event(user, "mfa_trusted_device_login", request)
                return self.get_response(request)
            if request.path.startswith("/api/"):
                return JsonResponse(
                    {
                        "detail": "Informe o código do aplicativo autenticador.",
                        "mfa_required": True,
                    },
                    status=403,
                )
            return redirect("/entrar/?mfa=pendente")
        return self.get_response(request)
