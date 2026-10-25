"""Seed the M1 demo organisation, project group and users (plan.md T28).

Run it after ``make up`` (and ``make bootstrap``)::

    uv run python scripts/demo/seed.py

It is idempotent: every row is upserted by its natural key, so running it twice leaves the database
unchanged and prints the same ids.

The seed needs the ``nexus_owner`` role because ``nexus_app`` may only read ``orgs``
(db/migrations/0001_init.up.sql). The connection URL is resolved in this order:

1. ``--owner-url``;
2. ``NEXUS_DATABASE_OWNER_URL`` (set by ``make bootstrap`` and the integration fixtures);
3. ``NEXUS_DATABASE_URL`` with the ``nexus_owner`` credentials and ``NEXUS_OWNER_DB_PASSWORD``.

The script temporarily points ``NEXUS_DATABASE_URL`` at the owner URL so all writes go through
``nexus_common.db.session_scope`` / ``Repository`` (no private engine).
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy.engine import make_url

from nexus_common.config import get_settings
from nexus_common.context import task_context
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import Org, ProjectGroup, ProjectGroupMember, User

DEMO_ORG_CODE = "demo-broker"
DEMO_ORG_NAME = "示例证券股份有限公司"
DEMO_GROUP_CODE = "demo-ipo"
DEMO_GROUP_NAME = "IPO 核查组"
ACTOR = "svc:demo-seed"

#: (keycloak_sub, display_name, email, roles) - roles only shape the printed dev token.
DEMO_USERS: tuple[tuple[str, str, str, str], ...] = (
    ("demo-analyst", "演示分析师", "analyst@demo.nexus", "analyst"),
    ("demo-reviewer", "演示复核人", "reviewer@demo.nexus", "reviewer"),
)


class _OrgRepo(Repository[Org]):
    model = Org


class _GroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class _UserRepo(Repository[User]):
    model = User


class _MemberRepo(Repository[ProjectGroupMember]):
    model = ProjectGroupMember


@dataclass(frozen=True)
class DemoUser:
    sub: str
    display_name: str
    email: str
    role: str
    user_id: uuid.UUID


@dataclass(frozen=True)
class SeedResult:
    org_id: uuid.UUID
    org_code: str
    org_name: str
    group_id: uuid.UUID
    group_code: str
    group_name: str
    users: tuple[DemoUser, ...]


# --------------------------------------------------------------------------- connection


def resolve_owner_url(explicit: str | None = None) -> str:
    """Owner-role URL, or a clear error explaining what to set (see the module docstring)."""
    if explicit:
        return explicit
    from_env = os.environ.get("NEXUS_DATABASE_OWNER_URL", "").strip()
    if from_env:
        return from_env

    settings = get_settings()
    password = os.environ.get("NEXUS_OWNER_DB_PASSWORD") or settings.owner_db_password.get_secret_value()
    if not password:
        raise SystemExit(
            "cannot locate the nexus_owner connection URL: set NEXUS_DATABASE_OWNER_URL "
            "or NEXUS_OWNER_DB_PASSWORD (make env writes the latter)."
        )
    return (
        make_url(settings.database_url)
        .set(username="nexus_owner", password=password)
        .render_as_string(hide_password=False)
    )


@contextmanager
def _owner_engine(url: str) -> Iterator[None]:
    """Temporarily run ``session_scope`` against the owner URL, then restore the app settings."""
    previous = os.environ.get("NEXUS_DATABASE_URL")
    os.environ["NEXUS_DATABASE_URL"] = url
    get_settings.cache_clear()
    reset_engine()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("NEXUS_DATABASE_URL", None)
        else:
            os.environ["NEXUS_DATABASE_URL"] = previous
        get_settings.cache_clear()
        reset_engine()


# --------------------------------------------------------------------------- seed


def seed_demo(
    *,
    owner_url: str | None = None,
    org_code: str = DEMO_ORG_CODE,
    org_name: str = DEMO_ORG_NAME,
    group_code: str = DEMO_GROUP_CODE,
    group_name: str = DEMO_GROUP_NAME,
) -> SeedResult:
    """Create (or re-use) the demo tenant and return its ids. Safe to call repeatedly."""
    with _owner_engine(resolve_owner_url(owner_url)):
        with task_context(None, ACTOR), session_scope(None) as session:
            org = _OrgRepo(session).upsert(
                ["code"],
                {"code": org_code, "name": org_name, "kind": "broker"},
                index_where=Org.is_deleted == 0,
                update_fields=["name", "kind", "updated_by"],
            )
            org_id = org.id

        with task_context(org_id, ACTOR), session_scope(org_id) as session:
            group = _GroupRepo(session).upsert(
                ["org_id", "code"],
                {"org_id": org_id, "code": group_code, "name": group_name},
                index_where=ProjectGroup.is_deleted == 0,
                update_fields=["name", "updated_by"],
            )
            group_id = group.id

            users: list[DemoUser] = []
            for sub, display_name, email, role in DEMO_USERS:
                user = _UserRepo(session).upsert(
                    ["keycloak_sub"],
                    {
                        "org_id": org_id,
                        "keycloak_sub": sub,
                        "display_name": display_name,
                        "email": email,
                    },
                    index_where=User.is_deleted == 0,
                    update_fields=["org_id", "display_name", "email", "updated_by"],
                )
                _MemberRepo(session).upsert(
                    ["group_id", "user_id"],
                    {"org_id": org_id, "group_id": group_id, "user_id": user.id},
                    index_where=ProjectGroupMember.is_deleted == 0,
                    update_fields=["updated_by"],
                )
                users.append(
                    DemoUser(
                        sub=sub,
                        display_name=display_name,
                        email=email,
                        role=role,
                        user_id=user.id,
                    )
                )

    return SeedResult(
        org_id=org_id,
        org_code=org_code,
        org_name=org_name,
        group_id=group_id,
        group_code=group_code,
        group_name=group_name,
        users=tuple(users),
    )


def token_commands(result: SeedResult) -> list[str]:
    """The ``make dev-token`` lines printed after seeding (one per demo user)."""
    return [
        f"make dev-token ORG={result.org_code} ROLES={user.role} GROUPS={result.group_code} SUB={user.sub}"
        for user in result.users
    ]


def render(result: SeedResult) -> str:
    lines = [
        "演示数据已就绪（可重复运行，不会产生重复记录）",
        f"机构: {result.org_name} ({result.org_code}) {result.org_id}",
        f"项目组: {result.group_name} ({result.group_code}) {result.group_id}",
        "用户: " + ", ".join(f"{user.sub}（{user.display_name}）" for user in result.users),
        "",
        "把下面的 token 粘贴到 http://localhost:5173 的登录页：",
    ]
    for user, command in zip(result.users, token_commands(result), strict=True):
        lines.append(f"  {user.role}: {command}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed the Cyron Nexus M1 demo tenant and users.")
    parser.add_argument("--owner-url", default=None, help="nexus_owner connection URL (optional)")
    parser.add_argument("--org-code", default=DEMO_ORG_CODE)
    parser.add_argument("--org-name", default=DEMO_ORG_NAME)
    parser.add_argument("--group-code", default=DEMO_GROUP_CODE)
    parser.add_argument("--group-name", default=DEMO_GROUP_NAME)
    args = parser.parse_args(argv)

    result = seed_demo(
        owner_url=args.owner_url,
        org_code=args.org_code,
        org_name=args.org_name,
        group_code=args.group_code,
        group_name=args.group_name,
    )
    sys.stdout.write(render(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
