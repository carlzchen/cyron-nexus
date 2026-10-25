"""ABAC (spec 3.2, architecture.md 4.2). Single entry point for every project-scoped gateway route.

Worker-owned (task gateway-core). M1 implements P1 and P2, plus the reviewer-list part of P3/P4. M2 moves the
same decisions to OPA. Keep this module free of DB IO: callers load the project (with its group and members)
and pass it in, so the rules stay pure and unit-testable.
"""

from __future__ import annotations

from typing import Any, Literal

from nexus_common.auth import Principal
from nexus_common.errors import NexusError
from nexus_common.models import Project

Action = Literal["read", "create", "run", "review", "comment", "manage_members", "retry_task"]

#: Roles that may read a project once the project is visible to the principal.
_READ_ROLES = frozenset({"analyst", "reviewer", "org_admin"})


def _not_found() -> NexusError:
    # Never distinguish "does not exist" from "exists but is outside your wall".
    return NexusError("PROJECT_NOT_FOUND", "project not found")


def _forbidden() -> NexusError:
    return NexusError("FORBIDDEN", "missing required role")


def _is_deleted(project: Any) -> bool:
    return bool(getattr(project, "is_deleted", 0))


def _project_group_code(project: Any) -> str | None:
    """Project group code from the eager-loaded relationship (or a lightweight fake in unit tests)."""
    group = getattr(project, "group", None)
    if group is not None:
        code = getattr(group, "code", None)
        if isinstance(code, str) and code:
            return code
    code = getattr(project, "group_code", None)
    if isinstance(code, str) and code:
        return code
    return None


def _group_visible(principal: Principal, project: Any) -> bool:
    code = _project_group_code(project)
    if code is not None:
        return code in principal.group_codes
    # A caller may hand us objects that only expose group ids (integration fixtures do not need this, but
    # keeping the fallback makes the rule usable with light-weight test doubles).
    group_ids = getattr(principal, "group_ids", None)
    if group_ids:
        try:
            return project.group_id in group_ids
        except AttributeError:  # pragma: no cover - only malformed fakes
            return False
    return False


def _member_rows(project: Any) -> list[Any]:
    for attr in ("project_members", "members"):
        rows = getattr(project, attr, None)
        if rows:
            return list(rows)
    return []


def _listed_reviewer(principal: Principal, project: Any) -> bool:
    """True when the principal is on the project's reviewer list.

    Literal ``reviewer_user_ids``/``reviewers`` attributes are accepted for unit-test doubles; production
    callers eager-load ``project_members`` in :func:`nexus_gateway.deps.load_project`.
    """
    if principal.user_id is None:
        return False
    for attr in ("reviewer_user_ids", "reviewers"):
        ids = getattr(project, attr, None)
        if ids:
            for item in ids:
                value = getattr(item, "user_id", item)
                if value == principal.user_id:
                    return True
    for member in _member_rows(project):
        if getattr(member, "member_role", None) != "reviewer":
            continue
        if getattr(member, "is_deleted", 0):
            continue
        if getattr(member, "user_id", None) == principal.user_id:
            return True
    return False


def _is_project_creator(principal: Principal, project: Any) -> bool:
    created_by = getattr(project, "created_by", None)
    if not isinstance(created_by, str) or not created_by:
        return False
    if principal.actor and created_by == principal.actor:
        return True
    if principal.user_id is not None:
        return created_by == f"user:{principal.user_id}"
    return False


def _visible(principal: Principal, project: Any) -> bool:
    """P1/P2 + reviewer-list visibility; role requirements are checked separately."""
    if project is None or _is_deleted(project):
        return False
    if getattr(project, "org_id", None) != principal.org_id:
        return False
    # P5: org admins can manage/view every project of their own org (restricted content is M2).
    if principal.has("org_admin"):
        return True
    if _is_project_creator(principal, project):
        return True
    if _group_visible(principal, project):
        return True
    return _listed_reviewer(principal, project)


def _require_read_role(principal: Principal) -> None:
    if not (principal.roles & _READ_ROLES):
        raise _forbidden()


def authorize(principal: Principal, action: Action, project: Project | None) -> None:
    """Raise NexusError('PROJECT_NOT_FOUND') when the project is invisible to the principal (wrong org, wrong
    group for analysts, soft-deleted, or None); NexusError('FORBIDDEN') when visible but the role is missing.

    ``create`` is the exception: a project does not exist yet, so only the analyst role is checked here and the
    route validates the requested project group separately.
    """
    if action == "create":
        if not principal.has("analyst"):
            raise _forbidden()
        return

    if not _visible(principal, project):
        raise _not_found()

    assert project is not None  # _visible() rejects None

    if action == "read":
        _require_read_role(principal)
        return

    if action in ("run", "retry_task"):
        # contracts/openapi.yaml: starting/cancelling runs and retrying tasks require analyst.
        if not principal.has("analyst"):
            raise _forbidden()
        return

    if action == "comment":
        # Comment is the one review action analysts may perform: analyst in the project group, or a
        # reviewer (the reviewer-list path is already part of visibility).
        if not (principal.has("analyst") or principal.has("reviewer")):
            raise _forbidden()
        return

    if action == "review":
        # confirm / dismiss / acknowledge / complete review: reviewer role AND the project reviewer list.
        if not principal.has("reviewer") or not _listed_reviewer(principal, project):
            raise _forbidden()
        return

    if action == "manage_members":
        # contracts/openapi.yaml: org_admin or the project creator.
        if not (principal.has("org_admin") or _is_project_creator(principal, project)):
            raise _forbidden()
        return

    raise ValueError(f"unknown action: {action!r}")  # pragma: no cover - Literal is exhaustive


__all__ = ["Action", "authorize"]
