"""GET /me and GET /org/users. Contracts: contracts/openapi.yaml (tags: me)."""

from __future__ import annotations

import uuid
from collections import defaultdict
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Org, ProjectGroup, ProjectMember, User
from nexus_contracts.generated.api import GroupRef, Me, OrgRef, OrgUser, OrgUserPage, Role
from nexus_gateway.deps import (
    RateLimitState,
    RequestIdJSONResponse,
    gateway_principal,
    install_gateway_principal_resolver,
    rate_limited,
    rate_limited_response,
    validate_request_id,
)

router = APIRouter(tags=["me"], dependencies=[Depends(validate_request_id)])


@router.on_event("startup")
def _install_resolver() -> None:
    install_gateway_principal_resolver()


RoleName = Literal["platform_admin", "org_admin", "analyst", "reviewer"]


def _me(principal: Principal) -> Me:
    with session_scope(principal.org_id) as session:
        user = session.get(User, principal.user_id) if principal.user_id is not None else None
        org = session.get(Org, principal.org_id)
        groups = []
        if principal.group_codes:
            groups = list(
                session.execute(
                    select(ProjectGroup)
                    .where(
                        ProjectGroup.org_id == principal.org_id,
                        ProjectGroup.code.in_(principal.group_codes),
                        ProjectGroup.is_deleted == 0,
                    )
                    .order_by(ProjectGroup.code)
                )
                .scalars()
                .all()
            )

    display_name = (
        user.display_name
        if user is not None
        else (principal.actor.removeprefix("user:") or principal.org_code or str(principal.user_id))
    )
    return Me(
        user_id=principal.user_id or principal.org_id,
        display_name=display_name,
        org=OrgRef(
            id=principal.org_id,
            code=org.code if org is not None else principal.org_code,
            name=org.name if org is not None else principal.org_code,
        ),
        roles=[Role(root=cast(RoleName, role)) for role in sorted(principal.roles)],
        groups=[GroupRef(id=group.id, code=group.code, name=group.name) for group in groups],
    )


def _roles_by_user(
    session: object, user_ids: list[uuid.UUID], principal: Principal
) -> dict[uuid.UUID, set[str]]:
    """Project roles are the only role evidence mirrored in Postgres (M1 users table stores no roles).

    Reviewer/analyst membership in any of the org's projects is used for /org/users filtering. The current
    caller's token roles are added from the verified token so they can always find themselves; Keycloak's admin
    API replaces this source in M2.
    """
    roles: dict[uuid.UUID, set[str]] = defaultdict(set)
    if user_ids:
        rows = session.execute(  # type: ignore[attr-defined]
            select(ProjectMember.user_id, ProjectMember.member_role).where(
                ProjectMember.org_id == principal.org_id,
                ProjectMember.user_id.in_(user_ids),
                ProjectMember.is_deleted == 0,
            )
        ).all()
        for user_id, member_role in rows:
            roles[user_id].add(member_role)
    if principal.user_id is not None:
        roles[principal.user_id].update(principal.roles)
    return roles


def _org_users(
    principal: Principal,
    role: RoleName | None,
    q: str | None,
    page: int,
    size: int,
) -> OrgUserPage:
    if not (principal.has("analyst") or principal.has("org_admin")):
        raise NexusError("FORBIDDEN", "analyst or org_admin role required")

    if page < 1 or size < 1 or size > 100:
        return OrgUserPage(items=[], page=page, size=size, total=0)

    with session_scope(principal.org_id) as session:
        users = list(
            session.execute(
                select(User)
                .where(User.org_id == principal.org_id, User.is_deleted == 0)
                .order_by(User.display_name, User.id)
            )
            .scalars()
            .all()
        )
        by_user = _roles_by_user(session, [user.id for user in users], principal)

    needle = q.casefold() if q else None
    selected: list[OrgUser] = []
    for user in users:
        user_roles = by_user.get(user.id, set())
        if role is not None and role not in user_roles:
            continue
        if needle and needle not in user.display_name.casefold() and needle not in user.email.casefold():
            continue
        selected.append(
            OrgUser(
                user_id=user.id,
                display_name=user.display_name,
                email=user.email,
                roles=[Role(root=cast(RoleName, item)) for item in sorted(user_roles)],
            )
        )

    total = len(selected)
    offset = (page - 1) * size
    return OrgUserPage(items=selected[offset : offset + size], page=page, size=size, total=total)


@router.get(
    "/me",
    response_model=Me,
    response_class=RequestIdJSONResponse,
    operation_id="getMe",
)
def get_me(
    current: Annotated[Principal, Depends(gateway_principal)],
    limit: Annotated[RateLimitState, Depends(rate_limited(enforce=False))],
) -> Me | RequestIdJSONResponse:
    if limit.retry_after is not None:
        return rate_limited_response(limit.retry_after)
    return _me(current)


@router.get(
    "/org/users",
    response_model=OrgUserPage,
    response_class=RequestIdJSONResponse,
    operation_id="listOrgUsers",
)
def list_org_users(
    current: Annotated[Principal, Depends(gateway_principal)],
    limit: Annotated[RateLimitState, Depends(rate_limited(enforce=False))],
    role: Annotated[RoleName | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    page: Annotated[int, Query()] = 1,
    size: Annotated[int, Query()] = 20,
) -> OrgUserPage | RequestIdJSONResponse:
    if limit.retry_after is not None:
        return rate_limited_response(limit.retry_after)
    return _org_users(current, role, q, page, size)


__all__ = ["router"]
