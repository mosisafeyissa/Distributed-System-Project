from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4

import jwt
from django.utils import timezone
from freight_platform.errors import PlatformError

from .keys import active_issuer
from .models import RefreshToken, User
from .timing import stage

USER_SECONDS = 900
SERVICE_SECONDS = 300
REFRESH_LIFETIME = timedelta(days=7)


def token_hash(raw):
    return sha256(raw.encode("ascii")).hexdigest()


def access_token(subject, role, audience, lifetime):
    with stage("signing_key"):
        private_key, kid = active_issuer()
    issued_at = int(timezone.now().timestamp())
    with stage("signing"):
        access = jwt.encode(
            {
                "iss": "freight-auth",
                "aud": audience,
                "sub": subject,
                "roles": [role],
                "iat": issued_at,
                "exp": issued_at + lifetime,
                "jti": str(uuid4()),
            },
            private_key,
            algorithm="RS256",
            headers={"kid": kid},
        )
    return {"accessToken": access, "expiresIn": lifetime}


def issue(user, previous=None):
    """Issue inside the caller's audit transaction, with the prior row locked."""
    response = access_token(str(user.pk), user.role, "freight-api", USER_SECONDS)
    now = timezone.now()
    raw = token_urlsafe(32)
    replacement = RefreshToken.objects.create(
        user=user,
        token_hash=token_hash(raw),
        expires_at=now + REFRESH_LIFETIME,
        session_id=previous.session_id if previous else uuid4(),
    )
    if previous:
        previous.revoked_at = now
        previous.replaced_by = replacement
        previous.save(update_fields=["revoked_at", "replaced_by"])
    return {**response, "refreshToken": raw}


def rotate(raw):
    # Acquire locks in the same order as logout. The user lock also serializes
    # revocation with a refresh presented using a different link in the chain.
    digest = token_hash(raw)
    user = (
        User.objects.select_for_update(of=("self",))
        .filter(refreshtoken__token_hash=digest, is_active=True)
        .first()
    )
    previous = RefreshToken.objects.select_for_update().filter(user=user, token_hash=digest).first()
    if previous is None or previous.revoked_at is not None or previous.expires_at <= timezone.now():
        raise PlatformError("INVALID_REFRESH_TOKEN", "Invalid refresh token", 401)
    return user, issue(user, previous)
