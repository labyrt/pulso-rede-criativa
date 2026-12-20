from django.urls import path

from .views import (
    BlockView,
    ConnectionsView,
    DiscoverCreatorsView,
    FollowView,
    LoginView,
    LogoutView,
    MfaConfirmView,
    MfaDisableView,
    MfaSetupView,
    MfaStatusView,
    MfaVerifyView,
    MeView,
    ProfileView,
    RegisterView,
    TokenLoginView,
)

urlpatterns = [
    path("register/", RegisterView.as_view(), name="register"),
    path("login/", LoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("token/", TokenLoginView.as_view(), name="token"),
    path("me/", MeView.as_view(), name="me"),
    path("mfa/status/", MfaStatusView.as_view(), name="mfa-status"),
    path("mfa/setup/", MfaSetupView.as_view(), name="mfa-setup"),
    path("mfa/confirm/", MfaConfirmView.as_view(), name="mfa-confirm"),
    path("mfa/verify/", MfaVerifyView.as_view(), name="mfa-verify"),
    path("mfa/disable/", MfaDisableView.as_view(), name="mfa-disable"),
    path("creators/", DiscoverCreatorsView.as_view(), name="creators"),
    path("profiles/<str:username>/", ProfileView.as_view(), name="profile"),
    path("profiles/<str:username>/follow/", FollowView.as_view(), name="follow"),
    path("profiles/<str:username>/block/", BlockView.as_view(), name="block"),
    path("profiles/<str:username>/<str:kind>/", ConnectionsView.as_view(), name="connections"),
]
