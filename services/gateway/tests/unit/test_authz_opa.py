"""T50 OPA ABAC unit tests (P1-P5, fail closed, off mode, malformed decisions). No database needed.

The OPA HTTP call is mocked with respx. The mock evaluates the request payload with a small Python
reference that mirrors ``deploy/opa/policy.rego``; ``test_policy_suite_passes`` additionally runs the
real Rego suite when the ``opa`` CLI is installed (the gate image may not ship it).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from nexus_common import resilience
from nexus_common.auth import Principal
from nexus_common.config import get_settings
from nexus_common.errors import NexusError
from nexus_common.models import Project
from nexus_gateway.authz import authorize

ORG_A = uuid.uuid4()
ORG_B = uuid.uuid4()
USER_ID = uuid.uuid4()
REVIEWER_ID = uuid.uuid4()
OPA_ENDPOINT = "http://localhost:8181/v1/data/nexus/authz/decision"
REPO_ROOT = Path(__file__).resolve().parents[4]
ACTIONS = frozenset({"read", "write", "review", "export_approve", "manage_members", "manage_project"})


@pytest.fixture(autouse=True)
def _opa_on(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("NEXUS_OPA_MODE", "on")
    monkeypatch.setenv("NEXUS_OPA_URL", "http://localhost:8181")
    get_settings.cache_clear()
    resilience.reset_breakers()
    yield
    resilience.reset_breakers()
    get_settings.cache_clear()


def principal(
    *roles: str,
    org_id: uuid.UUID = ORG_A,
    groups: tuple[str, ...] = ("g1",),
    user_id: uuid.UUID | None = USER_ID,
) -> Principal:
    return Principal(
        user_id=user_id,
        org_id=org_id,
        org_code="broker-a",
        roles=frozenset(roles),  # type: ignore[arg-type]
        group_codes=frozenset(groups),
        actor=f"user:{user_id}" if user_id else "svc:test",
    )


def project(
    *,
    org_id: uuid.UUID = ORG_A,
    group_code: str = "g1",
    confidentiality: str = "normal",
    created_by: str = "user:someone-else",
    reviewers: tuple[uuid.UUID, ...] = (),
    analysts: tuple[uuid.UUID, ...] = (),
    is_deleted: int = 0,
) -> Project:
    members = [
        SimpleNamespace(user_id=reviewer, member_role="reviewer", is_deleted=0) for reviewer in reviewers
    ]
    members += [SimpleNamespace(user_id=analyst, member_role="analyst", is_deleted=0) for analyst in analysts]
    row = Project(
        id=uuid.uuid4(),
        org_id=org_id,
        group_id=uuid.uuid4(),
        scenario="cn_ipo",
        issuer_key=f"sse:{uuid.uuid4().hex}",
        title="Project",
        confidentiality=confidentiality,
        status="created",
        created_by=created_by,
        is_deleted=is_deleted,
    )
    # Plain attributes on a transient ORM instance keep the test double DB-free:
    # authz reads `group_code` when the `group` relationship is not loaded and `members`
    # when `project_members` is empty.
    row.group_code = group_code  # type: ignore[attr-defined]
    row.members = members  # type: ignore[attr-defined]
    return row


def _reference_decision(payload: dict[str, Any]) -> tuple[bool, str]:
    """Python mirror of deploy/opa/policy.rego (keeps the mocked decision honest)."""
    user = payload["user"]
    proj = payload["project"]
    action = payload["action"]
    if user["org_id"] != proj["org_id"]:
        return False, "not_found:p1_org_mismatch"
    if action not in ACTIONS:
        return False, "forbidden:action_not_allowed"

    roles = set(user["roles"])
    groups = set(user["project_groups"])
    reviewers = set(proj["reviewer_ids"])
    analysts = set(proj["analyst_ids"])
    user_id = user.get("id") or ""
    actor = user.get("actor") or ""
    restricted = proj["confidentiality"] == "restricted"
    in_group = proj["group_id"] in groups
    listed = bool(user_id) and user_id in reviewers
    analyst = bool(user_id) and user_id in analysts
    creator = (bool(user_id) and proj["created_by"] == f"user:{user_id}") or (
        bool(actor) and proj["created_by"] == actor
    )

    visible = (
        (in_group and (not restricted or "analyst" in roles))
        or ("reviewer" in roles and (not restricted or listed))
        or ("org_admin" in roles and (not restricted or listed))
    )

    if action in {"manage_members", "manage_project"} and ("org_admin" in roles or creator):
        return True, "ok:p5_org_admin_manage" if "org_admin" in roles else "ok:creator"

    if not visible:
        if restricted and not listed and ("reviewer" in roles or "org_admin" in roles):
            return False, "not_found:restricted_not_listed"
        return False, "not_found:not_visible"

    if action == "read":
        if "analyst" in roles and in_group:
            return True, "ok:p2_analyst_group"
        if "reviewer" in roles and (not restricted or listed):
            return True, "ok:p3_reviewer_listed" if restricted else "ok:p3_reviewer_org"
        if "org_admin" in roles and (not restricted or listed):
            return True, "ok:p5_org_admin_listed" if restricted else "ok:p5_org_admin"
        return False, "forbidden:missing_role"
    if action == "write":
        if "analyst" in roles and in_group:
            return True, "ok:p2_analyst_group"
        return False, "forbidden:missing_role"
    if action == "review":
        if "reviewer" in roles and listed:
            return True, "ok:p3_reviewer_listed"
        return False, "forbidden:missing_role"
    if action == "export_approve":
        if "reviewer" in roles and listed and (analyst or creator):
            return False, "self_review:four_eyes"
        if "reviewer" in roles and listed:
            return True, "ok:p4_export_reviewer"
        return False, "forbidden:missing_role"
    return False, "forbidden:missing_role"


def _mock_opa() -> respx.Route:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)["input"]
        allow, reason = _reference_decision(payload)
        return httpx.Response(200, json={"result": {"allow": allow, "reason": reason}})

    return respx.post(OPA_ENDPOINT).mock(side_effect=handler)


def _expect(exc: pytest.ExceptionInfo[NexusError], code: str) -> None:
    assert exc.value.code == code


# ------------------------------------------------------------------ P1-P5 (AC1: ten cases)


@respx.mock
def test_p1_same_org_analyst_allowed() -> None:
    _mock_opa()
    authorize(principal("analyst"), "read", project())
    # P1 positive: the OPA request carries the org boundary and relative group code.
    body = json.loads(respx.calls.last.request.content)["input"]
    assert body["user"]["org_id"] == str(ORG_A)
    assert body["project"]["org_id"] == str(ORG_A)
    assert body["project"]["group_id"] == "g1"


@respx.mock
def test_p1_cross_org_denied_even_for_platform_admin() -> None:
    _mock_opa()
    with pytest.raises(NexusError) as exc:
        authorize(principal("platform_admin", org_id=ORG_B, groups=()), "read", project())
    _expect(exc, "PROJECT_NOT_FOUND")


@respx.mock
def test_p2_analyst_in_group_allowed() -> None:
    _mock_opa()
    authorize(principal("analyst", groups=("g1",)), "read", project(group_code="g1"))


@respx.mock
def test_p2_analyst_other_group_not_found() -> None:
    _mock_opa()
    with pytest.raises(NexusError) as exc:
        authorize(principal("analyst", groups=("g2",)), "read", project(group_code="g1"))
    _expect(exc, "PROJECT_NOT_FOUND")


@respx.mock
def test_p3_reviewer_cross_group_normal_allowed() -> None:
    _mock_opa()
    authorize(principal("reviewer", groups=("g2",)), "read", project(group_code="g1"))


@respx.mock
def test_p3_reviewer_restricted_not_listed_not_found() -> None:
    _mock_opa()
    with pytest.raises(NexusError) as exc:
        authorize(
            principal("reviewer", groups=("g2",)),
            "read",
            project(group_code="g1", confidentiality="restricted"),
        )
    _expect(exc, "PROJECT_NOT_FOUND")


@respx.mock
def test_p3_reviewer_restricted_listed_allowed() -> None:
    _mock_opa()
    authorize(
        principal("reviewer", groups=("g2",)),
        "read",
        project(group_code="g1", confidentiality="restricted", reviewers=(USER_ID,)),
    )


@respx.mock
def test_p3_reviewer_in_project_group_still_needs_the_list() -> None:
    """Group membership is not the reviewer list: restricted projects require reviewer_ids even in-group."""
    _mock_opa()
    with pytest.raises(NexusError) as exc:
        authorize(
            principal("reviewer", groups=("g1",)),
            "read",
            project(group_code="g1", confidentiality="restricted"),
        )
    _expect(exc, "PROJECT_NOT_FOUND")


@respx.mock
def test_p4_listed_reviewer_can_approve_export() -> None:
    _mock_opa()
    authorize(
        principal("reviewer", groups=("g2",)),
        "export_approve",
        project(confidentiality="restricted", reviewers=(USER_ID,), analysts=(REVIEWER_ID,)),
    )


@respx.mock
def test_p4_analyst_reviewer_is_self_review() -> None:
    _mock_opa()
    with pytest.raises(NexusError) as exc:
        authorize(
            principal("analyst", "reviewer"),
            "export_approve",
            project(reviewers=(USER_ID,), analysts=(USER_ID,)),
        )
    _expect(exc, "SELF_REVIEW_FORBIDDEN")


@respx.mock
def test_p5_org_admin_can_manage_members() -> None:
    _mock_opa()
    authorize(
        principal("org_admin", groups=()),
        "manage_members",
        project(confidentiality="restricted"),
    )


@respx.mock
def test_p5_org_admin_restricted_read_requires_list() -> None:
    _mock_opa()
    with pytest.raises(NexusError) as exc:
        authorize(
            principal("org_admin", groups=()),
            "read",
            project(confidentiality="restricted"),
        )
    _expect(exc, "PROJECT_NOT_FOUND")


# ------------------------------------------------------------------ AC5 / edge cases


@respx.mock
def test_opa_unavailable_fails_closed() -> None:
    respx.post(OPA_ENDPOINT).mock(side_effect=httpx.ConnectError("opa down"))
    with pytest.raises(NexusError) as exc:
        authorize(principal("analyst"), "read", project())
    _expect(exc, "INTERNAL_ERROR")
    assert exc.value.status == 500


@pytest.mark.parametrize(
    "body",
    [
        {"result": {"reason": "ok:p2_analyst_group"}},
        {"result": "true"},
        {"result": None},
        {},
        {"result": {"allow": "true", "reason": "ok"}},
    ],
)
@respx.mock
def test_malformed_opa_response_is_denied(body: dict[str, Any]) -> None:
    respx.post(OPA_ENDPOINT).mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(NexusError) as exc:
        authorize(principal("analyst"), "read", project())
    _expect(exc, "FORBIDDEN")


@respx.mock
def test_invalid_json_opa_response_is_denied() -> None:
    respx.post(OPA_ENDPOINT).mock(return_value=httpx.Response(200, content=b"not-json"))
    with pytest.raises(NexusError) as exc:
        authorize(principal("analyst"), "read", project())
    _expect(exc, "FORBIDDEN")


@respx.mock
def test_empty_group_analyst_is_not_found() -> None:
    _mock_opa()
    with pytest.raises(NexusError) as exc:
        authorize(principal("analyst", groups=()), "read", project())
    _expect(exc, "PROJECT_NOT_FOUND")


@respx.mock
def test_empty_group_analyst_cannot_see_their_own_project() -> None:
    """P2 wins over the creator shortcut: no group claim means 404, not even for the creator."""
    _mock_opa()
    with pytest.raises(NexusError) as exc:
        authorize(
            principal("analyst", groups=()),
            "read",
            project(created_by=f"user:{USER_ID}"),
        )
    _expect(exc, "PROJECT_NOT_FOUND")


@respx.mock
def test_reviewer_who_is_org_admin_is_still_blocked_by_four_eyes() -> None:
    _mock_opa()
    with pytest.raises(NexusError) as exc:
        authorize(
            principal("reviewer", "org_admin"),
            "export_approve",
            project(reviewers=(USER_ID,), analysts=(USER_ID,)),
        )
    _expect(exc, "SELF_REVIEW_FORBIDDEN")

    # The same reviewer/org_admin is eligible when not an analyst member or creator.
    authorize(
        principal("reviewer", "org_admin"),
        "export_approve",
        project(reviewers=(USER_ID,), analysts=(REVIEWER_ID,), created_by="user:creator"),
    )


@respx.mock
def test_platform_admin_never_reads_project_content() -> None:
    _mock_opa()
    for org_id, groups in ((ORG_B, ()), (ORG_A, ())):
        with pytest.raises(NexusError) as exc:
            authorize(
                principal("platform_admin", org_id=org_id, groups=groups),
                "read",
                project(),
            )
        _expect(exc, "PROJECT_NOT_FOUND")


def test_off_mode_uses_local_rules_and_skips_opa(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NEXUS_OPA_MODE", "off")
    with respx.mock:
        route = respx.post(OPA_ENDPOINT).mock(
            return_value=httpx.Response(200, json={"result": {"allow": True, "reason": "ok"}})
        )
        authorize(principal("analyst", groups=("g1",)), "read", project(group_code="g1"))
        with pytest.raises(NexusError) as exc:
            authorize(principal("analyst", groups=("g2",)), "read", project(group_code="g1"))
        _expect(exc, "PROJECT_NOT_FOUND")
    assert route.call_count == 0


def test_opa_receives_exact_attributes() -> None:
    reviewer_id = uuid.uuid4()
    analyst_id = uuid.uuid4()
    creator_id = uuid.uuid4()
    current = project(
        reviewers=(reviewer_id,),
        analysts=(analyst_id,),
        created_by=f"user:{creator_id}",
    )
    with respx.mock:
        route = _mock_opa()
        authorize(principal("reviewer", groups=("g2",)), "read", current)
    payload = json.loads(route.calls.last.request.content)["input"]
    assert payload["action"] == "read"
    assert payload["user"] == {
        "id": str(USER_ID),
        "actor": f"user:{USER_ID}",
        "org_id": str(ORG_A),
        "roles": ["reviewer"],
        "project_groups": ["g2"],
    }
    assert payload["project"]["group_id"] == "g1"
    assert payload["project"]["confidentiality"] == "normal"
    assert payload["project"]["reviewer_ids"] == [str(reviewer_id)]
    # The creator is always an analyst for P4 (even if the membership row is missing).
    assert payload["project"]["analyst_ids"] == sorted({str(analyst_id), str(creator_id)})
    assert payload["project"]["created_by"] == f"user:{creator_id}"


def test_policy_suite_passes() -> None:
    """Runs the real Rego tests when the OPA CLI is available (skipped otherwise)."""
    opa = shutil.which("opa")
    if opa is None:
        pytest.skip("opa CLI is not installed")
    proc = subprocess.run(
        [opa, "test", "deploy/opa"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, f"opa test failed:\n{proc.stdout}\n{proc.stderr}"
