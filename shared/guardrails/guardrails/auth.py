"""POC authentication: HS256 JWTs signed with $JWT_SECRET.

Every service verifies the caller's token and reads the roles from it. The
full RBAC matrix (which role may call which route and tool) is Step 2.8.

POC ONLY. Production: tokens from an identity provider (OIDC), asymmetric
signatures (RS256/ES256) checked against the IdP's JWKS, short lifetimes,
and mTLS or workload identity between services.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import jwt

ALGORITHM = "HS256"
ISSUER = "ai-claims-assistant-dev"
MIN_SECRET_LENGTH = 32

# Human roles (the adjuster workbench) plus the agent's service identity.
ROLES = frozenset(
    {"adjuster", "senior_adjuster", "clinical_reviewer", "auditor", "claims_agent"}
)


class AuthError(Exception):
    """Token missing, invalid, expired, or the secret is not configured."""


@dataclass(frozen=True)
class Principal:
    """The verified caller. Built only from a verified token, never from a request body."""

    subject: str
    roles: frozenset[str]

    def has_any(self, *roles: str) -> bool:
        return bool(self.roles & set(roles))


def jwt_secret(secret: str | None = None) -> str:
    secret = secret or os.environ.get("JWT_SECRET", "")
    if len(secret) < MIN_SECRET_LENGTH:
        raise AuthError(
            f"JWT_SECRET must be set to at least {MIN_SECRET_LENGTH} characters. "
            'Generate one with: uv run python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )
    return secret


def create_token(
    subject: str,
    roles: list[str] | set[str] | tuple[str, ...],
    *,
    secret: str | None = None,
    ttl_minutes: int = 60,
) -> str:
    """Mint a dev token. Only for local use and tests; production tokens come from the IdP."""
    unknown = set(roles) - ROLES
    if unknown:
        raise ValueError(f"unknown roles: {sorted(unknown)}")
    now = datetime.now(timezone.utc)
    claims = {
        "sub": subject,
        "roles": sorted(roles),
        "iss": ISSUER,
        "iat": now,
        "exp": now + timedelta(minutes=ttl_minutes),
    }
    return jwt.encode(claims, jwt_secret(secret), algorithm=ALGORITHM)


def verify_token(token: str, *, secret: str | None = None) -> Principal:
    """Verify signature, issuer and expiry. Unknown roles are dropped, never trusted."""
    try:
        claims = jwt.decode(
            token,
            jwt_secret(secret),
            algorithms=[ALGORITHM],
            issuer=ISSUER,
            options={"require": ["sub", "exp", "iat", "iss"]},
        )
    except jwt.PyJWTError as exc:
        raise AuthError(f"invalid token: {type(exc).__name__}") from exc
    roles = claims.get("roles") or []
    if not isinstance(roles, list):
        raise AuthError("invalid token: roles must be a list")
    return Principal(subject=str(claims["sub"]), roles=frozenset(r for r in roles if r in ROLES))

