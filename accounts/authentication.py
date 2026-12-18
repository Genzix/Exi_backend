from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken

from .sessions import session_is_live


class VersionedJWTAuthentication(JWTAuthentication):
    """Reject JWTs whose device was logged out, or issued before the user's
    latest token_version."""

    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if not session_is_live(user, validated_token):
            raise InvalidToken('Token has been revoked.')
        return user
