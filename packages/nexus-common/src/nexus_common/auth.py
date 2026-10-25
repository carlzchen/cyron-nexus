"""Authentication & principal (architecture.md 4.2).

Planner-owned: Principal, ROLES, header names.
Worker-owned (task "common-auth"): verify_token, make_dev_token, principal, internal_principal,
encode_principal_header, decode_principal_header.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal

Role = Literal["platform_admin", "org_admin", "analyst", "reviewer"]
ROLES: tuple[Role, ...] = ("platform_admin", "org_admin", "analyst", "reviewer")

PRINCIPAL_HEADER = "X-Nexus-Principal"
SERVICE_TOKEN_HEADER = "X-Nexus-Service-Token"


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


def verify_token(token: str) -> dict:
    """Verify a bearer JWT (dev HS256 or OIDC RS256 per settings.auth_mode) and return its claims.

    Raises NexusError("UNAUTHORIZED") for bad signature/audience/missing claims and
    NexusError("TOKEN_EXPIRED") for expired tokens. Claim contract: architecture.md 4.2.
    """
    raise NotImplementedError("task common-auth")


def make_dev_token(
    *, sub: str, org_code: str, roles: list[str], groups: list[str], ttl_s: int = 8 * 3600
) -> str:
    """Create a dev-mode HS256 JWT with the same claim layout as Keycloak (used by `make dev-token`, tests)."""
    raise NotImplementedError("task common-auth")


def principal() -> Principal:
    """FastAPI dependency for gateway: parse Authorization header, verify, upsert users row, resolve org and
    group ids, bind org/actor into nexus_common.context. Use as `p: Principal = Depends(principal)`."""
    raise NotImplementedError("task common-auth")


def internal_principal() -> Principal:
    """FastAPI dependency for internal services: require valid X-Nexus-Service-Token, decode X-Nexus-Principal,
    bind context. Missing/invalid -> NexusError('UNAUTHORIZED')."""
    raise NotImplementedError("task common-auth")


def encode_principal_header(p: Principal) -> str:
    """base64url(JSON) of Principal for X-Nexus-Principal."""
    raise NotImplementedError("task common-auth")


def decode_principal_header(value: str) -> Principal:
    raise NotImplementedError("task common-auth")
