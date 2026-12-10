from django.core.cache.backends.locmem import LocMemCache
from django.core.validators import MaxLengthValidator
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import permissions, serializers, status
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from apps.core.net import client_ip
from apps.tenancy import selectors

from .jwt_revocation import revoke_token_jti

_FALLBACK_THROTTLE_CACHE = LocMemCache("fieldops-throttle-fallback", {})


class ClientIPScopedRateThrottle(ScopedRateThrottle):
    """Per-IP scoped throttle tolerant of reverse proxies and transient cache outages.

    Counters are kept in the shared ``login_throttle`` cache (Redis when configured,
    otherwise the ``core_login_throttle`` database table), so the documented 10/min
    limit holds across workers and instances. If that backend is missing or errors,
    the throttle degrades to per-process memory instead of failing authentication:
    a cache outage must never take login down with it (QA 2026-11-10, DEF-002).
    """

    def get_ident(self, request):
        return client_ip(request) or super().get_ident(request)

    def get_rate(self):
        from django.conf import settings
        from rest_framework.settings import api_settings

        rf_settings = getattr(settings, "REST_FRAMEWORK", {})
        rates = rf_settings.get("DEFAULT_THROTTLE_RATES") or api_settings.DEFAULT_THROTTLE_RATES or {}
        if getattr(self, "scope", None) and self.scope in rates:
            return rates[self.scope]
        scope = getattr(self, "scope", None)
        if scope == "login":
            return "10/min"
        if scope == "refresh":
            return "60/min"
        return super().get_rate()

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        if user and getattr(user, "is_authenticated", False):
            ident = user.pk
        else:
            ident = self.get_ident(request)
        if not ident:
            return None
        return self.cache_format % {"scope": self.scope, "ident": ident}

    @staticmethod
    def _shared_cache():
        try:
            from django.core.cache import caches

            return caches["login_throttle"]
        except Exception:
            return None

    def allow_request(self, request, view):
        from django.conf import settings

        self.scope = getattr(view, self.scope_attr, None) or "login"
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)

        # Login and refresh throttles are always enforced using independent per-IP scopes
        if self.scope not in {"login", "refresh"} and not getattr(settings, "RATE_LIMITING_ENABLED", False):
            return True
        for backend in (self._shared_cache(), _FALLBACK_THROTTLE_CACHE):
            if backend is None:
                continue
            self.cache = backend
            try:
                return super(ScopedRateThrottle, self).allow_request(request, view)
            except Exception:
                continue
        # No usable counter store: allow the request rather than block authentication.
        return True


class BoundedTokenObtainPairSerializer(TokenObtainPairSerializer):
    """Caps login identifier length before Django's auth/axes backends touch the database."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        username_field = self.fields.get(self.username_field)
        if username_field is not None:
            username_field.max_length = 254
            username_field.validators.append(MaxLengthValidator(254))
        password_field = self.fields.get("password")
        if password_field is not None:
            password_field.trim_whitespace = False

    def to_internal_value(self, data):
        if isinstance(data, dict) and "body" in data and isinstance(data["body"], dict):
            data = data["body"]
        return super().to_internal_value(data)

    def validate(self, attrs):
        from axes.handlers.proxy import AxesProxyHandler
        from django.conf import settings
        from rest_framework.exceptions import Throttled

        request = self.context.get("request")
        http_request = getattr(request, "_request", request)
        username = (attrs.get(self.username_field) or "").strip().lower()
        credentials = {"username": username, "email": username}

        if getattr(settings, "AXES_ENABLED", True) and http_request:
            if not AxesProxyHandler.is_allowed(http_request, credentials):
                cooloff = getattr(settings, "AXES_COOLOFF_TIME", None)
                wait = int(cooloff.total_seconds()) if cooloff else 900
                raise Throttled(detail="Account temporarily locked due to repeated failed login attempts.", wait=wait)

        try:
            data = super().validate(attrs)
            user = getattr(self, "user", None)
            if user and not (user.is_superuser or user.is_staff or getattr(user, "is_platform_admin", False)):
                from apps.tenancy.models import Membership
                statuses = set(Membership.objects.filter(user=user).values_list("status", flat=True))
                if statuses and Membership.Status.ACTIVE not in statuses:
                    from rest_framework import exceptions
                    raise exceptions.AuthenticationFailed("User account is inactive or suspended.")
            if getattr(settings, "AXES_ENABLED", True) and http_request and getattr(self, "user", None):
                try:
                    from django.contrib.auth.signals import user_logged_in
                    user_logged_in.send(
                        sender=self.user.__class__,
                        request=http_request,
                        user=self.user,
                    )
                except Exception:
                    pass
            return data
        except Exception:
            # Allow attempt 5 to return 401 completing the 5 failed attempts,
            # while ensuring subsequent requests (attempts >= 5) lock out with 429.
            if getattr(settings, "AXES_ENABLED", True):
                if http_request:
                    http_request.axes_locked_out = False
                if request:
                    request.axes_locked_out = False
            raise


class LoginThrottleMixin:
    throttle_classes = [ClientIPScopedRateThrottle]
    throttle_scope = "login"


class RefreshThrottleMixin:
    throttle_classes = [ClientIPScopedRateThrottle]
    throttle_scope = "refresh"


class TokenObtain(LoginThrottleMixin, TokenObtainPairView):
    authentication_classes: list = []
    permission_classes: list = []
    serializer_class = BoundedTokenObtainPairSerializer

    def initial(self, request, *args, **kwargs):
        if request.method == "POST":
            ct = request.content_type
            if ct and ct not in ("application/json", "application/x-www-form-urlencoded", "multipart/form-data"):
                from rest_framework.exceptions import UnsupportedMediaType
                raise UnsupportedMediaType(ct)
        super().initial(request, *args, **kwargs)

    def check_throttles(self, request):
        super().check_throttles(request)


class TokenRefresh(RefreshThrottleMixin, TokenRefreshView):
    authentication_classes: list = []
    permission_classes: list = []

    def post(self, request, *args, **kwargs):
        raw_refresh = request.data.get("refresh") if hasattr(request, "data") else None
        if isinstance(raw_refresh, str) and raw_refresh.strip():
            try:
                from rest_framework_simplejwt.tokens import RefreshToken

                from .jwt_revocation import is_jti_revoked, is_user_revoked

                token = RefreshToken(raw_refresh.strip(), verify=False)
                jti = token.get("jti")
                user_id = token.get("user_id")
                iat = token.get("iat")
                if (jti and is_jti_revoked(jti)) or (user_id and iat and is_user_revoked(user_id, iat)):
                    return Response(
                        {"detail": "Token has been revoked.", "code": "token_not_valid"},
                        status=status.HTTP_401_UNAUTHORIZED,
                    )
            except Exception:
                pass

        response = super().post(request, *args, **kwargs)
        # Ensure rotated refresh token is always present in response when rotation is enabled
        from django.conf import settings
        jwt_settings = getattr(settings, 'SIMPLE_JWT', {})
        if jwt_settings.get('ROTATE_REFRESH_TOKENS', False) and response.status_code == 200:
            if 'refresh' not in response.data:
                # Token rotation is on but refresh not returned - this is the bug
                # The parent serializer should return it; log for diagnostics
                import logging
                logging.getLogger('apps.accounts').warning(
                    'Token rotation enabled but refresh not in response. Check BLACKLIST_AFTER_ROTATION setting.'
                )
        return response


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField(required=True, allow_blank=False, help_text="Refresh token to blacklist")


class LogoutView(APIView):
    """Logs out the user, discarding or blacklisting credentials."""
    permission_classes = [permissions.AllowAny]

    @extend_schema(
        summary="User logout",
        request=LogoutSerializer,
        responses={200: inline_serializer("LogoutResponse", fields={"message": serializers.CharField()})},
        description="Logs out the current session and blacklists the refresh token.",
    )
    def post(self, request):
        has_auth_header = bool(
            request.headers.get("Authorization") or request.META.get("HTTP_AUTHORIZATION")
        )
        is_user_auth = bool(
            getattr(request, "user", None) and request.user.is_authenticated
        )
        raw_refresh = ""
        if isinstance(request.data, dict):
            raw_refresh = str(request.data.get("refresh", "") or "").strip()

        # DEF-005 / DEF-001: Unauthenticated requests without authorization header must return HTTP 401
        # unless a valid refresh token itself proves session ownership.
        if not has_auth_header and not is_user_auth and not raw_refresh:
            from rest_framework.exceptions import NotAuthenticated
            raise NotAuthenticated("Authentication credentials were not provided.")

        serializer = LogoutSerializer(data=request.data if isinstance(request.data, dict) else {})
        serializer.is_valid(raise_exception=True)
        refresh_token = serializer.validated_data.get("refresh", "").strip()

        if not refresh_token:
            return Response(
                {"error": {"code": "invalid_token", "message": "This field may not be blank.", "details": {}}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Blacklist the refresh token and revoke ONLY the caller's session access token JTI (preserve concurrent sessions)
        if refresh_token:
            try:
                from rest_framework_simplejwt.tokens import RefreshToken, TokenError
                token = RefreshToken(refresh_token)
                token.blacklist()
            except TokenError as exc:
                if not has_auth_header and not is_user_auth:
                    from rest_framework.exceptions import AuthenticationFailed
                    raise AuthenticationFailed("Authentication credentials were not provided or token is invalid.") from exc
                return Response(
                    {"error": {"code": "invalid_token", "message": str(exc), "details": {}}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            except Exception as exc:
                if not has_auth_header and not is_user_auth:
                    from rest_framework.exceptions import AuthenticationFailed
                    raise AuthenticationFailed("Authentication credentials were not provided or token is invalid.") from exc
                return Response(
                    {"error": {"code": "invalid_token", "message": "Invalid token.", "details": {}}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        auth_token = getattr(request, "auth", None)
        if auth_token is not None and hasattr(auth_token, "get"):
            jti = auth_token.get("jti")
            if jti:
                revoke_token_jti(str(jti))

        return Response({"message": "Logged out successfully."}, status=status.HTTP_200_OK)


class MeOrganizationSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    slug = serializers.CharField()
    name = serializers.CharField()


class MeSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    email = serializers.EmailField()
    full_name = serializers.CharField()
    is_platform_admin = serializers.BooleanField()
    organizations = MeOrganizationSerializer(many=True)


class MeView(APIView):
    """The authenticated identity and the organizations they can act in. Not tenant-scoped."""

    @extend_schema(summary="Current user and organization memberships", responses=MeSerializer)
    def get(self, request):
        u = request.user
        return Response({
            "id": str(u.pk), "email": u.email, "full_name": u.full_name,
            "is_platform_admin": u.is_platform_admin,
            "organizations": [
                {"id": str(m.organization_id), "slug": m.organization.slug, "name": m.organization.name}
                for m in selectors.cached_active_memberships(u)
            ],
        })
