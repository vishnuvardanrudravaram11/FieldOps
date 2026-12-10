from django.utils.translation import gettext_lazy as _
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken

from .jwt_revocation import check_token_and_preload_user_ver, get_cached_jwt_user


class FieldOpsJWTAuthentication(JWTAuthentication):
    """
    JWT Authentication backend with server-side revocation checking.

    Rejects tokens whose individual JTI or user identity was invalidated on logout,
    resolving AUTH-074 (immediate revocation of access tokens on session termination),
    while batching Redis lookups and caching active user records via short-TTL versioning.
    """

    def get_validated_token(self, raw_token: bytes):
        token = super().get_validated_token(raw_token)

        jti = token.get("jti")
        user_id = token.get("user_id")
        iat = token.get("iat")
        revoked, _auth_ver = check_token_and_preload_user_ver(jti, user_id, iat)
        if revoked:
            raise InvalidToken({"detail": _("Token has been revoked."), "code": "token_revoked"})

        return token

    def get_user(self, validated_token):
        user_id = validated_token.get("user_id")
        if not user_id:
            return super().get_user(validated_token)
        return get_cached_jwt_user(
            user_id,
            lambda: super(FieldOpsJWTAuthentication, self).get_user(validated_token),
        )


class FieldOpsJWTAuthenticationExtension(OpenApiAuthenticationExtension):
    target_class = "apps.accounts.auth.FieldOpsJWTAuthentication"
    name = "jwtAuth"

    def get_security_requirement(self, auto_schema):
        return {"jwtAuth": []}

    def get_security_definition(self, auto_schema):
        return {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
        }
