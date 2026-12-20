"""Block session-authenticated access until MFA is verified.

Password login verifies the code before creating the session, but social
(allauth), native handoff and allauth's own login pages create a session
first. This middleware is the safety net for those paths: while MFA is
active and the session has not presented a code, only the verification
step itself (plus logout and the login page) is reachable.

Token-authenticated API requests have no session user and are not gated
here; tokens are revoked when MFA is enabled or disabled, and a token
should be treated as a credential equivalent to a verified session.
"""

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
            and MfaCredential.objects.filter(user=user, is_active=True).exists()
        ):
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
