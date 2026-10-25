"""ABAC unit tests (T13 AC1–AC3 and the P1/P2/P4 rule matrix). No database needed."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from nexus_common.auth import Principal
from nexus_common.errors import NexusError
from nexus_gateway.authz import authorize

ORG_A = uuid.uuid4()
ORG_B = uuid.uuid4()
USER_ID = uuid.uuid4()


def principal(
    *roles: str,
    org_id: uuid.UUID = ORG_A,
    groups: tuple[str, ...] = (),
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
    created_by: str = "user:someone-else",
    is_deleted: int = 0,
    reviewers: tuple[uuid.UUID, ...] = (),
) -> SimpleNamespace:
    members = [
        SimpleNamespace(user_id=reviewer, member_role="reviewer", is_deleted=0) for reviewer in reviewers
    ]
    return SimpleNamespace(
        id=uuid.uuid4(),
        org_id=org_id,
        group_id=uuid.uuid4(),
        group=SimpleNamespace(code=group_code),
        created_by=created_by,
        is_deleted=is_deleted,
        project_members=members,
    )


def assert_code(exc: pytest.ExceptionInfo[NexusError], code: str) -> None:
    assert exc.value.code == code


def test_ac1_other_org_project_is_not_found_even_for_org_admin() -> None:
    with pytest.raises(NexusError) as exc:
        authorize(principal("org_admin"), "read", project(org_id=ORG_B))
    assert_code(exc, "PROJECT_NOT_FOUND")


def test_ac2_analyst_outside_project_group_is_not_found() -> None:
    with pytest.raises(NexusError) as exc:
        authorize(principal("analyst", groups=("g2",)), "read", project(group_code="g1"))
    assert_code(exc, "PROJECT_NOT_FOUND")


def test_ac3_listed_reviewer_can_read_across_groups() -> None:
    authorize(
        principal("reviewer", groups=("g2",)),
        "read",
        project(group_code="g1", reviewers=(USER_ID,)),
    )


def test_analyst_in_project_group_can_read_and_run() -> None:
    p = project(group_code="g1")
    authorize(principal("analyst", groups=("g1",)), "read", p)
    authorize(principal("analyst", groups=("g1",)), "run", p)
    authorize(principal("analyst", groups=("g1",)), "retry_task", p)
    authorize(principal("analyst", groups=("g1",)), "create", p)


def test_create_without_project_only_checks_analyst_role() -> None:
    authorize(principal("analyst"), "create", None)
    # The project group/visibility is validated by the route with group_id; create itself only checks the role.
    authorize(principal("analyst"), "create", project(org_id=ORG_B))

    with pytest.raises(NexusError) as reviewer:
        authorize(principal("reviewer"), "create", None)
    assert_code(reviewer, "FORBIDDEN")

    with pytest.raises(NexusError) as no_role:
        authorize(principal(), "create", None)
    assert_code(no_role, "FORBIDDEN")


def test_comment_allows_analyst_in_group_or_listed_reviewer() -> None:
    listed = project(reviewers=(USER_ID,))
    authorize(principal("analyst", groups=("g1",)), "comment", project())
    authorize(principal("reviewer", groups=("g2",)), "comment", listed)

    with pytest.raises(NexusError) as analyst_outside:
        authorize(principal("analyst", groups=("g2",)), "comment", project())
    assert_code(analyst_outside, "PROJECT_NOT_FOUND")

    with pytest.raises(NexusError) as reviewer_not_listed:
        authorize(principal("reviewer", groups=("g2",)), "comment", project())
    assert_code(reviewer_not_listed, "PROJECT_NOT_FOUND")

    with pytest.raises(NexusError) as missing_role:
        authorize(principal(groups=("g1",)), "comment", project())
    assert_code(missing_role, "FORBIDDEN")


def test_reviewer_outside_group_and_not_on_list_is_not_found() -> None:
    with pytest.raises(NexusError) as exc:
        authorize(principal("reviewer", groups=("g2",)), "read", project())
    assert_code(exc, "PROJECT_NOT_FOUND")


def test_soft_deleted_project_is_not_found() -> None:
    with pytest.raises(NexusError) as exc:
        authorize(
            principal("analyst", groups=("g1",)),
            "read",
            project(is_deleted=1),
        )
    assert_code(exc, "PROJECT_NOT_FOUND")


def test_none_project_is_not_found() -> None:
    with pytest.raises(NexusError) as exc:
        authorize(principal("analyst", groups=("g1",)), "read", None)
    assert_code(exc, "PROJECT_NOT_FOUND")


def test_visible_but_missing_role_is_forbidden() -> None:
    with pytest.raises(NexusError) as exc:
        authorize(principal(groups=("g1",)), "read", project())
    assert_code(exc, "FORBIDDEN")


def test_platform_admin_cannot_read_project_content() -> None:
    with pytest.raises(NexusError) as exc:
        authorize(principal("platform_admin"), "read", project())
    assert_code(exc, "PROJECT_NOT_FOUND")


def test_run_requires_analyst_even_for_listed_reviewer() -> None:
    with pytest.raises(NexusError) as exc:
        authorize(
            principal("reviewer", groups=("g1",)),
            "run",
            project(reviewers=(USER_ID,)),
        )
    assert_code(exc, "FORBIDDEN")


def test_review_requires_reviewer_role_and_the_project_list() -> None:
    listed = project(reviewers=(USER_ID,))
    authorize(principal("reviewer", groups=("g1",)), "review", listed)

    with pytest.raises(NexusError) as missing_role:
        authorize(principal("analyst", groups=("g1",)), "review", listed)
    assert_code(missing_role, "FORBIDDEN")

    with pytest.raises(NexusError) as not_listed:
        authorize(principal("reviewer", groups=("g1",)), "review", project())
    assert_code(not_listed, "FORBIDDEN")


def test_manage_members_allows_org_admin_or_project_creator_only() -> None:
    p = project(created_by=f"user:{USER_ID}")
    authorize(principal("org_admin"), "manage_members", project())
    authorize(principal("analyst", groups=("g1",)), "manage_members", p)

    with pytest.raises(NexusError) as exc:
        authorize(
            principal("analyst", groups=("g1",), user_id=uuid.uuid4()),
            "manage_members",
            project(),
        )
    assert_code(exc, "FORBIDDEN")
