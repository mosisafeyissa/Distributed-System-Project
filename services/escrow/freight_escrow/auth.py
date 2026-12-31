from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid5

from freight_platform.errors import PlatformError
from freight_platform.jwt import ROLES, JwksCache, TokenVerifier
from freight_platform.listeners import INTERNAL_AUDIENCE, PUBLIC_AUDIENCE


def build_verifiers(jwks_url):
    cache = JwksCache(jwks_url)
    public_verifier = TokenVerifier(cache, audience=PUBLIC_AUDIENCE)
    internal_verifier = TokenVerifier(cache, audience=INTERNAL_AUDIENCE)
    return cache, public_verifier, internal_verifier


def principal_from_claims(claims):
    sub = claims.get("sub")
    roles = claims.get("roles")
    if not isinstance(sub, str) or not sub or not isinstance(roles, list) or len(roles) != 1:
        raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
    role = roles[0]
    if not isinstance(role, str) or role not in ROLES:
        raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
    try:
        actor_id = UUID(sub)
    except ValueError:
        if role != "SERVICE":
            raise PlatformError("INVALID_TOKEN", "Invalid access token", 401) from None
        actor_id = uuid5(NAMESPACE_URL, f"freight-auth:service:{sub}")
    return SimpleNamespace(pk=actor_id, sub=sub, role=role, is_authenticated=True, claims=claims)
