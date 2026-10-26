"""ABAC (spec 3.2, architecture.md 4.2). Single entry point for every project-scoped gateway route.

M1 implemented P1/P2 locally. T50 moves the decision to OPA (``deploy/opa``) and keeps the M1 rules as
an offline fallback selected by ``NEXUS_OPA_MODE=off``. The module stays free of business DB reads:
callers load the project (with its group and members) via :func:`nexus_gateway.deps.load_project` and
pass it in. The only write is the audit row for a denied decision (T50 AC2).

Input/output contract with ``deploy/opa/policy.rego``::

    input  = {user: {id, actor, org_id, roles, project_groups},
              project: {org_id, group_id, confidentiality, reviewer_ids, analyst_ids, created_by},
              action: "read" | "write" | "review" | "export_approve" |
                      "manage_members" | "manage_project"}
    output = {allow: bool, reason: "<prefix>:<code>"}

A deny reason prefix maps to the public error: ``not_found:`` -> 404 ``PROJECT_NOT_FOUND``,
``forbidden:`` -> 403 ``FORBIDDEN``, ``self_review:`` -> ``SELF_REVIEW_FORBIDDEN``. An OPA outage is fail
closed with 500 ``INTERNAL_ERROR``; a malformed response is treated as an ordinary deny.
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Literal

import httpx
from loguru import logger
from sqlalchemy.orm import object_session

from nexus_common import http as nexus_http
from nexus_common import resilience
from nexus_common.auth import Principal
from nexus_common.config import get_settings
from nexus_common.context import trace_id_var
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import AuditLog, Project

Action = Literal[
    "read",
    "write",
    "create",
    "run",
    "review",
    "comment",
    "export_approve",
    "manage_members",
    "manage_project",
    "retry_task",
]
OpaAction = Literal["read", "write", "review", "export_approve", "manage_members", "manage_project"]

OPA_DECISION_PATH = "/v1/data/nexus/authz/decision"
#: The decision point is on the request path: a slow OPA must not stall the gateway.
OPA_TIMEOUT_S = 0.3
OPA_MODE_ENV = "NEXUS_OPA_MODE"
_DISABLED_OPA_MODES = frozenset({"off", "0", "false", "no", "disabled"})
#: M1 actions that have no OPA counterpart; they keep the local rules even in OPA mode.
_LOCAL_ONLY_ACTIONS = frozenset({"create", "comment"})
_OPA_ACTION_MAP: dict[str, OpaAction] = {
    "read": "read",
    "write": "write",
    "review": "review",
    "export_approve": "export_approve",
    "manage_members": "manage_members",
    "manage_project": "manage_project",
    # M1 run/retry are content writes performed by analysts in the project group.
    "run": "write",
    "retry_task": "write",
}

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


def _is_project_analyst(principal: Principal, project: Any) -> bool:
    if principal.user_id is None:
        return False
    for attr in ("analyst_user_ids", "analysts"):
        ids = getattr(project, attr, None)
        if ids:
            for item in ids:
                value = getattr(item, "user_id", item)
                if value == principal.user_id:
                    return True
    for member in _member_rows(project):
        if getattr(member, "member_role", None) != "analyst":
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
    # M1 local fallback: org admins can view every project of their own org (restricted content is M2).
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


# ---------------------------------------------------------------- OPA bridge


def _opa_mode() -> str:
    """``NEXUS_OPA_MODE`` (on/off). The test environment defaults to off so the M1 suite stays offline;
    production and development default to on."""
    raw = os.environ.get(OPA_MODE_ENV)
    if raw is None or not raw.strip():
        return "off" if get_settings().env == "test" else "on"
    return raw.strip().lower()


def _opa_enabled() -> bool:
    return _opa_mode() not in _DISABLED_OPA_MODES


def _creator_user_id(project: Any) -> str | None:
    """``created_by`` stores ``user:<uuid>``; the id is added to ``analyst_ids`` for P4's creator check."""
    created_by = getattr(project, "created_by", None)
    if not isinstance(created_by, str) or not created_by.startswith("user:"):
        return None
    raw = created_by[len("user:") :]
    try:
        uuid.UUID(raw)
    except ValueError:
        return None
    return raw


def _member_user_ids(project: Any, role: str) -> set[str]:
    ids: set[str] = set()
    for member in _member_rows(project):
        if getattr(member, "member_role", None) != role:
            continue
        if getattr(member, "is_deleted", 0):
            continue
        user_id = getattr(member, "user_id", None)
        if user_id is not None:
            ids.add(str(user_id))
    for attr in (f"{role}_user_ids", f"{role}s"):
        for item in getattr(project, attr, None) or ():
            value = getattr(item, "user_id", item)
            if value is not None:
                ids.add(str(value))
    return ids


def _opa_input(principal: Principal, action: OpaAction, project: Any) -> dict[str, Any]:
    group = _project_group_code(project) or str(getattr(project, "group_id", ""))
    reviewer_ids = _member_user_ids(project, "reviewer")
    analyst_ids = _member_user_ids(project, "analyst")
    creator_id = _creator_user_id(project)
    if creator_id is not None:
        # The creator is always an analyst member through the normal create path; adding it here also
        # covers historical rows and keeps P4's "not the creator" rule independent of membership drift.
        analyst_ids.add(creator_id)
    return {
        "user": {
            "id": str(principal.user_id) if principal.user_id is not None else "",
            "actor": principal.actor,
            "org_id": str(principal.org_id),
            "roles": sorted(principal.roles),
            "project_groups": sorted(principal.group_codes),
        },
        "project": {
            "org_id": str(getattr(project, "org_id", "")),
            "group_id": group,
            "confidentiality": getattr(project, "confidentiality", "normal") or "normal",
            "reviewer_ids": sorted(reviewer_ids),
            "analyst_ids": sorted(analyst_ids),
            "created_by": getattr(project, "created_by", "") or "",
        },
        "action": action,
    }


def _ask_opa(payload: dict[str, Any]) -> Any:
    settings = get_settings()
    circuit = resilience.breaker("opa")

    def _request() -> httpx.Response:
        with nexus_http.client("opa", base_url=settings.opa_url, read_timeout_s=OPA_TIMEOUT_S) as http:
            # client() only takes a read timeout; the decision budget is 300ms end-to-end.
            http.timeout = httpx.Timeout(OPA_TIMEOUT_S)
            response = http.post(OPA_DECISION_PATH, json={"input": payload})
            response.raise_for_status()
            return response

    try:
        response = circuit.call(_request)
    except NexusError:
        raise
    except Exception as exc:  # network timeout, 5xx, open circuit, ...
        logger.warning("OPA decision point unavailable: {}", type(exc).__name__)
        raise NexusError("INTERNAL_ERROR", "authorization decision unavailable") from exc

    try:
        return response.json()
    except ValueError:
        # A reachable but malformed decision point is treated as a deny (T50 edge case), not an outage.
        logger.warning("OPA returned a non-JSON decision")
        return {}


def _parse_decision(body: Any) -> tuple[bool | None, str]:
    """Return ``(allow, reason)``; ``None`` means the response did not carry a boolean ``allow``."""
    if not isinstance(body, dict):
        return None, ""
    result = body.get("result")
    if not isinstance(result, dict):
        return None, ""
    allow = result.get("allow")
    reason = result.get("reason")
    text = reason if isinstance(reason, str) else ""
    if isinstance(allow, bool):
        return allow, text
    return None, text


def _raise_denied(reason: str, *, malformed: bool = False) -> None:
    if malformed:
        # "Consider it a deny": no allow field means the request is not authorized.
        raise _forbidden()
    prefix = reason.split(":", 1)[0]
    if prefix == "self_review":
        raise NexusError("SELF_REVIEW_FORBIDDEN", "four eyes: exporter cannot approve their own export")
    if prefix == "forbidden":
        raise _forbidden()
    if prefix == "not_found":
        raise _not_found()
    # Unknown deny reasons fail closed as "not visible" so a policy bug cannot leak existence.
    raise _not_found()


def _audit_denied(principal: Principal, action: Action, project: Any, reason: str) -> None:
    """Record a denied project decision (T50 AC2). Only possible for a persistent project row."""
    if not isinstance(project, Project) or object_session(project) is None:
        return
    actor = principal.actor or f"user:{principal.user_id}"
    try:
        with session_scope(principal.org_id) as session:
            session.add(
                AuditLog(
                    org_id=principal.org_id,
                    actor=actor,
                    action=f"abac.{action}",
                    target_type="project",
                    target_id=str(project.id),
                    result="denied",
                    detail={"reason": reason},
                    created_by=actor,
                    trace_id=trace_id_var.get() or None,
                )
            )
    except Exception as exc:  # pragma: no cover - audit must never turn a deny into an allow
        logger.warning("could not record denied ABAC decision: {}", type(exc).__name__)


def _authorize_online(principal: Principal, action: Action, project: Project | None) -> None:
    if action in _LOCAL_ONLY_ACTIONS:
        _authorize_local(principal, action, project)
        return
    if project is None or _is_deleted(project):
        raise _not_found()
    opa_action = _OPA_ACTION_MAP.get(action)
    if opa_action is None:
        raise ValueError(f"unknown action: {action!r}")  # pragma: no cover - Literal is exhaustive

    body = _ask_opa(_opa_input(principal, opa_action, project))
    allow, reason = _parse_decision(body)
    if allow is True:
        return
    _raise_denied(reason, malformed=allow is None)


def _authorize_local(principal: Principal, action: Action, project: Project | None) -> None:
    """The M1 rules (offline fallback)."""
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

    if action in ("run", "retry_task", "write"):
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

    if action in ("manage_members", "manage_project"):
        # contracts/openapi.yaml: org_admin or the project creator.
        if not (principal.has("org_admin") or _is_project_creator(principal, project)):
            raise _forbidden()
        return

    if action == "export_approve":
        # P4: reviewer + reviewer list + four eyes (not an analyst member or the creator).
        if not principal.has("reviewer") or not _listed_reviewer(principal, project):
            raise _forbidden()
        if _is_project_analyst(principal, project) or _is_project_creator(principal, project):
            raise NexusError("SELF_REVIEW_FORBIDDEN", "four eyes: exporter cannot approve their own export")
        return

    raise ValueError(f"unknown action: {action!r}")  # pragma: no cover - Literal is exhaustive


def authorize(principal: Principal, action: Action, project: Project | None) -> None:
    """Raise ``PROJECT_NOT_FOUND`` when the project is invisible (wrong org, wrong group, restricted
    without the reviewer list, soft-deleted or ``None``); ``FORBIDDEN`` when visible but role/action is
    missing; ``SELF_REVIEW_FORBIDDEN`` for an export four-eyes violation; and ``INTERNAL_ERROR`` when
    OPA is unavailable (fail closed).

    ``create`` is the exception: a project does not exist yet, so only the analyst role is checked here and
    the route validates the requested project group separately.
    """
    try:
        if _opa_enabled():
            _authorize_online(principal, action, project)
        else:
            _authorize_local(principal, action, project)
    except NexusError as exc:
        if exc.code in ("PROJECT_NOT_FOUND", "FORBIDDEN", "SELF_REVIEW_FORBIDDEN"):
            _audit_denied(principal, action, project, exc.code)
        raise


__all__ = ["OPA_DECISION_PATH", "OPA_MODE_ENV", "OPA_TIMEOUT_S", "Action", "authorize"]
