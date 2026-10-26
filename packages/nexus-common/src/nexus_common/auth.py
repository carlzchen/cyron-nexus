"""Authentication & principal (architecture.md 4.2).

Planner-owned: Principal, ROLES, header names.
Worker-owned (task "common-auth"): verify_token, make_dev_token, principal, internal_principal,
encode_principal_header, decode_principal_header.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import jwt
from fastapi import Request
from sqlalchemy import select

from nexus_common.config import get_settings
from nexus_common.context import actor_var, org_id_var
from nexus_common.db import Repository, session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Org, ProjectGroup, User

Role = Literal["platform_admin", "org_admin", "analyst", "reviewer"]
ROLES: tuple[Role, ...] = ("platform_admin", "org_admin", "analyst", "reviewer")

PRINCIPAL_HEADER = "X-Nexus-Principal"
SERVICE_TOKEN_HEADER = "X-Nexus-Service-Token"

#: Keycloak JWKS keys are cached for five minutes (task T32).
JWKS_CACHE_TTL_S = 300
#: Service-to-service principal headers are short lived (task T32: exp <= 60s).
PRINCIPAL_HEADER_MAX_TTL_S = 60
_OIDC_CERTS_PATH = "/protocol/openid-connect/certs"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _JwksEntry:
    keys: dict[str, Any]
    fetched_at: float


_jwks_cache: dict[str, _JwksEntry] = {}


@dataclass(frozen=True)
class Principal:
    user_id: uuid.UUID | None  # None for system actors
    org_id: uuid.UUID
    org_code: str
    roles: frozenset[Role] = field(default_factory=frozenset)
    group_codes: frozenset[str] = field(default_factory=frozenset)
    actor: str = ""  # "user:<id>" or "svc:<name>"

    def has(self, role: Role) -> bool:
        return role in self.roles


class PrincipalResolver(Protocol):
    """Resolve verified JWT claims into a Principal (users upsert + org/group lookup)."""

    def resolve(self, claims: dict) -> Principal: ...


class _DbPrincipalResolver:
    """Default resolver: look up the org by code, upsert the user, resolve project-group codes."""

    def resolve(self, claims: dict) -> Principal:
        sub = _required_str(claims, "sub")
        org_code = _required_str(claims, "org_code")
        roles = _filter_roles(claims)
        claimed_groups = _string_set(claims.get("groups"), "groups")
        display_name = _display_name(claims, sub)
        email = _email(claims, sub)

        with session_scope(None) as session:
            org = session.execute(
                select(Org).where(Org.code == org_code, Org.is_deleted == 0)
            ).scalar_one_or_none()
            if org is None:
                raise NexusError("UNAUTHORIZED", "unknown organisation")
            org_id = org.id
            resolved_org_code = org.code

        with session_scope(org_id) as session:
            user = Repository[User](session).upsert(
                ["keycloak_sub"],
                {
                    "org_id": org_id,
                    "keycloak_sub": sub,
                    "display_name": display_name,
                    "email": email,
                },
                index_where=User.is_deleted == 0,
                update_fields=["org_id", "display_name", "email"],
            )
            user_id = user.id
            group_codes: frozenset[str] = frozenset()
            if claimed_groups:
                rows = session.scalars(
                    select(ProjectGroup.code).where(
                        ProjectGroup.org_id == org_id,
                        ProjectGroup.is_deleted == 0,
                        ProjectGroup.code.in_(claimed_groups),
                    )
                ).all()
                group_codes = frozenset(rows)

        return Principal(
            user_id=user_id,
            org_id=org_id,
            org_code=resolved_org_code,
            roles=roles,
            group_codes=group_codes,
            actor=f"user:{user_id}",
        )


_resolver: PrincipalResolver | None = None


def set_principal_resolver(resolver: PrincipalResolver | None) -> None:
    """Install a PrincipalResolver (tests, or gateway wiring). ``None`` restores the default."""
    global _resolver
    _resolver = resolver


def _get_resolver() -> PrincipalResolver:
    return _resolver if _resolver is not None else _DbPrincipalResolver()


def _unauthorized(detail: str = "") -> NexusError:
    return NexusError("UNAUTHORIZED", detail)


def _required_str(claims: dict, name: str) -> str:
    value = claims.get(name)
    if not isinstance(value, str) or not value:
        raise _unauthorized(f"missing claim {name}")
    return value


def _filter_roles(claims: dict) -> frozenset[Role]:
    realm = claims.get("realm_access")
    raw_roles = realm.get("roles", []) if isinstance(realm, dict) else []
    if not isinstance(raw_roles, list):
        raise _unauthorized("invalid realm_access.roles")
    return frozenset(role for role in raw_roles if role in ROLES)


def _string_set(value: Any, name: str) -> frozenset[str]:
    if value is None:
        return frozenset()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _unauthorized(f"invalid claim {name}")
    return frozenset(value)


def _display_name(claims: dict, sub: str) -> str:
    for key in ("name", "preferred_username"):
        value = claims.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:100]
    return sub[:100]


def _email(claims: dict, sub: str) -> str:
    value = claims.get("email")
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return f"{sub}@dev.local".lower()


def clear_jwks_cache() -> None:
    """Drop the cached Keycloak signing keys (tests; key rotation after a config reload)."""
    _jwks_cache.clear()


def jwks_url() -> str:
    """Configured JWKS URL, or Keycloak's conventional certs endpoint derived from the issuer."""
    settings = get_settings()
    if settings.oidc_jwks_url:
        return settings.oidc_jwks_url
    if settings.oidc_issuer:
        return settings.oidc_issuer.rstrip("/") + _OIDC_CERTS_PATH
    raise _unauthorized("OIDC JWKS URL is not configured")


def _fetch_jwks(url: str) -> dict[str, Any]:
    """Fetch and parse one JWKS document into ``{kid: public_key}``."""
    from nexus_common.http import client  # local import: nexus_common.http imports this module

    with client("jwks", base_url=url) as http:
        response = http.get(url)
        response.raise_for_status()
        payload = response.json()

    raw_keys = payload.get("keys") if isinstance(payload, dict) else None
    if not isinstance(raw_keys, list) or not raw_keys:
        raise ValueError("JWKS document has no keys")

    keys: dict[str, Any] = {}
    unnamed: list[Any] = []
    for item in raw_keys:
        if not isinstance(item, dict) or item.get("kty") != "RSA":
            continue
        try:
            key = jwt.PyJWK(item, algorithm="RS256").key
        except Exception as exc:
            logger.debug("ignoring unusable JWKS key %r: %s", item.get("kid"), exc)
            continue
        kid = item.get("kid")
        if isinstance(kid, str) and kid:
            keys[kid] = key
        else:
            unnamed.append(key)
    if not keys and len(unnamed) == 1:
        keys[""] = unnamed[0]
    if not keys:
        raise ValueError("JWKS document has no usable RSA signing keys")
    return keys


def _load_jwks(url: str) -> dict[str, Any]:
    keys = _fetch_jwks(url)
    _jwks_cache[url] = _JwksEntry(keys=keys, fetched_at=time.time())
    return keys


def _jwks_keys(url: str) -> dict[str, Any]:
    """Cached JWKS keys. A failed refresh falls back to the last good keys; an empty cache is 401."""
    entry = _jwks_cache.get(url)
    if entry is not None and time.time() - entry.fetched_at < JWKS_CACHE_TTL_S:
        return entry.keys
    try:
        return _load_jwks(url)
    except NexusError:
        raise
    except Exception as exc:
        if entry is not None and entry.keys:
            logger.warning("OIDC JWKS refresh failed; continuing with cached keys: %s", exc)
            return entry.keys
        raise _unauthorized("OIDC signing keys are unavailable") from exc


def _signing_key(token: str, url: str) -> Any:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError as exc:
        raise _unauthorized("invalid token") from exc
    if header.get("alg") != "RS256":
        raise _unauthorized("unsupported token algorithm")
    kid = header.get("kid")

    keys = _jwks_keys(url)
    if isinstance(kid, str) and kid and kid in keys:
        return keys[kid]

    # Unknown kid while the cache is fresh: Keycloak may have rotated keys. Refresh once; on failure
    # keep the cached keys (and reject the unknown kid) instead of failing every request.
    entry = _jwks_cache.get(url)
    if entry is not None and time.time() - entry.fetched_at < JWKS_CACHE_TTL_S:
        try:
            keys = _load_jwks(url)
        except Exception:
            keys = entry.keys
        if isinstance(kid, str) and kid and kid in keys:
            return keys[kid]

    if not kid and len(keys) == 1:
        return next(iter(keys.values()))
    raise _unauthorized("unknown signing key")


def verify_oidc_token(token: str) -> dict:
    """Verify a Keycloak RS256 token against JWKS (iss/aud/exp/nbf) and return normalised claims.

    Expired tokens raise NexusError("TOKEN_EXPIRED"); bad signature, issuer, audience or missing
    required claims raise NexusError("UNAUTHORIZED"). JWKS fetch failures never escape as 500s.
    """
    settings = get_settings()
    url = jwks_url()
    try:
        key = _signing_key(token, url)
        claims: dict[str, Any] = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=settings.jwt_audience,
            issuer=settings.oidc_issuer or None,
            options={"require": ["exp"]},
        )
    except NexusError:
        raise
    except jwt.ExpiredSignatureError as exc:
        raise NexusError("TOKEN_EXPIRED", "token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise _unauthorized("invalid token") from exc
    except Exception as exc:  # malformed JWKS key, unexpected decode error
        raise _unauthorized("invalid token") from exc

    if not isinstance(claims, dict):
        raise _unauthorized("invalid token claims")
    return _normalize_claims(claims)


def _normalize_claims(claims: dict) -> dict:
    _required_str(claims, "sub")
    _required_str(claims, "org_code")

    realm = claims.get("realm_access")
    if realm is not None and not isinstance(realm, dict):
        raise _unauthorized("invalid realm_access")
    claims["realm_access"] = {"roles": sorted(_filter_roles(claims))}
    claims["groups"] = sorted(_string_set(claims.get("groups"), "groups"))
    return claims


def verify_token(token: str) -> dict:
    """Verify a bearer JWT (dev HS256 or OIDC RS256 per settings.auth_mode) and return its claims.

    Raises NexusError("UNAUTHORIZED") for bad signature/audience/missing claims and
    NexusError("TOKEN_EXPIRED") for expired tokens. Claim contract: architecture.md 4.2.
    """
    settings = get_settings()
    if settings.auth_mode == "oidc":
        if not settings.oidc_issuer and not settings.oidc_jwks_url:
            # No Keycloak endpoint configured: keep the pre-OIDC response for callers that only
            # flip NEXUS_AUTH_MODE without provisioning Keycloak (T02 behaviour).
            raise NexusError("NOT_IMPLEMENTED", "OIDC verification is not configured")
        return verify_oidc_token(token)

    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            settings.dev_jwt_secret.get_secret_value(),
            algorithms=["HS256"],
            audience=settings.jwt_audience,
            options={"require": ["exp"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise NexusError("TOKEN_EXPIRED", "token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise _unauthorized("invalid token") from exc

    if not isinstance(claims, dict):
        raise _unauthorized("invalid token claims")
    return _normalize_claims(claims)


def make_dev_token(
    *, sub: str, org_code: str, roles: list[str], groups: list[str], ttl_s: int = 8 * 3600
) -> str:
    """Create a dev-mode HS256 JWT with the same claim layout as Keycloak (used by `make dev-token`, tests)."""
    settings = get_settings()
    now = datetime.now(UTC)
    claims: dict[str, Any] = {
        "sub": sub,
        "org_code": org_code,
        "realm_access": {"roles": list(roles)},
        "groups": list(groups),
        "iat": now,
        "exp": now + timedelta(seconds=ttl_s),
        "aud": settings.jwt_audience,
    }
    return jwt.encode(claims, settings.dev_jwt_secret.get_secret_value(), algorithm="HS256")


def _bearer_token(request: Request) -> str:
    value = request.headers.get("Authorization")
    if not value:
        raise _unauthorized("missing Authorization header")
    scheme, _, credentials = value.partition(" ")
    token = credentials.strip()
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized("invalid Authorization header")
    return token


def principal(request: Request) -> Principal:
    """FastAPI dependency for gateway: parse Authorization header, verify, upsert users row, resolve org and
    group ids, bind org/actor into nexus_common.context. Use as `p: Principal = Depends(principal)`."""
    claims = verify_token(_bearer_token(request))
    resolved = _get_resolver().resolve(claims)
    org_id_var.set(resolved.org_id)
    actor_var.set(resolved.actor)
    return resolved


def _service_token_ok(value: str | None) -> bool:
    expected = get_settings().service_token.get_secret_value()
    if not value or not expected:
        return False
    return hmac.compare_digest(value, expected)


def internal_principal(request: Request) -> Principal:
    """FastAPI dependency for internal services: require valid X-Nexus-Service-Token, decode X-Nexus-Principal,
    bind context. Missing/invalid -> NexusError('UNAUTHORIZED')."""
    if not _service_token_ok(request.headers.get(SERVICE_TOKEN_HEADER)):
        raise _unauthorized("invalid service token")
    value = request.headers.get(PRINCIPAL_HEADER)
    if not value:
        raise _unauthorized("missing principal header")
    resolved = decode_principal_header(value)
    org_id_var.set(resolved.org_id)
    actor_var.set(resolved.actor)
    return resolved


def encode_principal_header(p: Principal, exp_seconds: int = PRINCIPAL_HEADER_MAX_TTL_S) -> str:
    """base64url(JSON) of Principal for X-Nexus-Principal, with a short-lived ``exp`` (default 60s)."""
    payload = {
        "user_id": str(p.user_id) if p.user_id is not None else None,
        "org_id": str(p.org_id),
        "org_code": p.org_code,
        "roles": sorted(p.roles),
        "group_codes": sorted(p.group_codes),
        "actor": p.actor,
        "exp": int(time.time()) + int(exp_seconds),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode_json(value: str) -> dict[str, Any]:
    try:
        padded = value + "=" * (-len(value) % 4)
        raw = base64.b64decode(padded, altchars=b"-_", validate=True)
        decoded = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise _unauthorized("invalid principal header") from None
    if not isinstance(decoded, dict):
        raise _unauthorized("invalid principal header")
    return decoded


def _header_uuid(data: dict[str, Any], name: str, *, required: bool) -> uuid.UUID | None:
    value = data.get(name)
    if value is None:
        if required:
            raise _unauthorized(f"missing principal field {name}")
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        raise _unauthorized(f"invalid principal field {name}") from None


def _header_expiry(data: dict[str, Any]) -> None:
    """Reject principal headers without an ``exp`` or with a lifetime longer than 60s."""
    value = data.get("exp")
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _unauthorized("missing principal field exp")
    now = time.time()
    if float(value) <= now:
        raise _unauthorized("expired principal header")
    if float(value) - now > PRINCIPAL_HEADER_MAX_TTL_S:
        raise _unauthorized("principal header lifetime exceeds 60s")


def decode_principal_header(value: str) -> Principal:
    data = _decode_json(value)
    _header_expiry(data)
    user_id = _header_uuid(data, "user_id", required=False)
    org_id = _header_uuid(data, "org_id", required=True)
    assert org_id is not None  # required=True guarantees it

    org_code = data.get("org_code", "")
    actor = data.get("actor", "")
    if not isinstance(org_code, str) or not isinstance(actor, str):
        raise _unauthorized("invalid principal header")
    roles = _string_set(data.get("roles"), "roles")
    group_codes = _string_set(data.get("group_codes"), "group_codes")
    return Principal(
        user_id=user_id,
        org_id=org_id,
        org_code=org_code,
        roles=frozenset(role for role in roles if role in ROLES),
        group_codes=group_codes,
        actor=actor,
    )
