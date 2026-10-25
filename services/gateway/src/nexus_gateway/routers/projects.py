"""projects, runs, review:complete, members, history, tasks, tasks/{id}:retry|skip, issues.

Contract: contracts/openapi.yaml (tags: projects). Every project-scoped route goes through
:func:`nexus_gateway.deps.load_project` (ABAC) and every id from the path through
:func:`nexus_gateway.deps.load_in_project` (sub-resource ownership).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import false, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from nexus_common.auth import Principal
from nexus_common.context import task_context, trace_id_var
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import (
    AuditLog,
    Document,
    EntityCandidate,
    EntityLink,
    ExtractionRun,
    Fact,
    Flag,
    Page,
    PipelineTask,
    Project,
    ProjectDocument,
    ProjectGroup,
    ProjectMember,
    ProjectRun,
    ProjectStatusChange,
    Review,
    User,
)
from nexus_common.projects import ALLOWED, transition
from nexus_contracts.generated.api import (
    DegradeReason,
    Exchange,
    ProjectCreate,
    ProjectDetail,
    ProjectIssues,
    ProjectMemberCreate,
    ProjectPage,
    ReasonBody,
    RunAccepted,
    StatusChange,
)
from nexus_contracts.generated.api import (
    PipelineTask as PipelineTaskModel,
)
from nexus_contracts.generated.api import (
    Project as ProjectModel,
)
from nexus_contracts.generated.api import (
    ProjectMember as ProjectMemberModel,
)
from nexus_gateway.authz import authorize
from nexus_gateway.clients import Internal
from nexus_gateway.deps import (
    _project_entity_ids,
    gateway_principal,
    load_in_project,
    load_project,
    rate_limited,
    validate_request_id,
)

router = APIRouter(
    tags=["projects"],
    dependencies=[Depends(validate_request_id), Depends(rate_limited())],
)

ProjectStatusName = Literal[
    "created",
    "ingesting",
    "parsing",
    "extracting",
    "enriching",
    "graphing",
    "ruling",
    "reviewing",
    "drafting",
    "done",
    "partial",
    "failed",
]
TaskStatusName = Literal["queued", "running", "succeeded", "failed", "dead", "skipped", "cancelled"]

_RUNNABLE_STATUSES = frozenset({"created", "partial", "done", "failed"})
_ACTIVE_RUN_STATUSES = ("running", "interrupted")
_RETRYABLE_TASK_STATUSES = frozenset({"failed", "dead"})


def _actor(principal: Principal) -> str:
    return principal.actor or f"user:{principal.user_id}"


def _audit(
    session: Any,
    principal: Principal,
    action: str,
    target_type: str,
    target_id: uuid.UUID | str,
    **detail: Any,
) -> None:
    session.add(
        AuditLog(
            org_id=principal.org_id,
            actor=_actor(principal),
            action=action,
            target_type=target_type,
            target_id=str(target_id),
            result="ok",
            detail=detail,
            created_by=_actor(principal),
            trace_id=trace_id_var.get() or None,
        )
    )


def _project_dict(project: Project) -> dict[str, Any]:
    return {
        "id": project.id,
        "scenario": project.scenario,
        "exchange": project.exchange,
        "board": project.board,
        "external_ref": project.external_ref,
        "issuer_key": project.issuer_key,
        "title": project.title,
        "group_id": project.group_id,
        "confidentiality": project.confidentiality,
        "status": project.status,
        "status_reason": project.status_reason,
        "degraded_level": project.degraded_level,
        "completeness": project.completeness,
        "current_run_no": project.current_run_no,
        "created_at": project.created_at,
        "updated_at": project.updated_at,
    }


def _project_model(project: Project) -> ProjectModel:
    return ProjectModel.model_validate(_project_dict(project))


def _visibility_clause(principal: Principal) -> Any | None:
    """SQL mirror of authz._visible for list queries (None means "no restriction")."""
    if principal.has("org_admin"):
        return None
    parts: list[Any] = []
    if principal.user_id is not None:
        parts.append(Project.created_by == principal.actor)
        parts.append(
            Project.id.in_(
                select(ProjectMember.project_id).where(
                    ProjectMember.user_id == principal.user_id,
                    ProjectMember.member_role == "reviewer",
                    ProjectMember.is_deleted == 0,
                )
            )
        )
    if principal.group_codes:
        parts.append(
            Project.group_id.in_(
                select(ProjectGroup.id).where(
                    ProjectGroup.org_id == principal.org_id,
                    ProjectGroup.code.in_(principal.group_codes),
                    ProjectGroup.is_deleted == 0,
                )
            )
        )
    return or_(*parts) if parts else false()


def _page_bounds(page: int, size: int) -> bool:
    return page >= 1 and 1 <= size <= 100


def _find_duplicate(principal: Principal, issuer_key: str) -> tuple[bool, uuid.UUID | None]:
    """Return (exists, visible_project_id); the id is only exposed when the caller may access it."""
    with session_scope(principal.org_id) as session:
        project = session.execute(
            select(Project).where(
                Project.org_id == principal.org_id,
                Project.issuer_key == issuer_key,
                Project.is_deleted == 0,
            )
        ).scalar_one_or_none()
    if project is None:
        return False, None
    try:
        load_project(project.id, principal, "read")
    except NexusError:
        return True, None
    return True, project.id


def _raise_project_exists(visible_id: uuid.UUID | None) -> None:
    if visible_id is None:
        raise NexusError("PROJECT_EXISTS", "a project for this issuer already exists")
    raise NexusError(
        "PROJECT_EXISTS",
        "a project for this issuer already exists",
        existing_project_id=str(visible_id),
    )


@router.get(
    "/projects",
    response_model=ProjectPage,
    operation_id="listProjects",
)
def list_projects(
    current: Annotated[Principal, Depends(gateway_principal)],
    status: Annotated[ProjectStatusName | None, Query()] = None,
    page: Annotated[int, Query()] = 1,
    size: Annotated[int, Query()] = 20,
) -> ProjectPage:
    if not _page_bounds(page, size):
        return ProjectPage(items=[], page=page, size=size, total=0)

    clauses: list[Any] = [Project.org_id == current.org_id, Project.is_deleted == 0]
    if status is not None:
        clauses.append(Project.status == status)
    visibility = _visibility_clause(current)
    if visibility is not None:
        clauses.append(visibility)

    with session_scope(current.org_id) as session:
        total = int(session.execute(select(func.count()).select_from(Project).where(*clauses)).scalar_one())
        rows = list(
            session.execute(
                select(Project)
                .where(*clauses)
                .order_by(Project.updated_at.desc(), Project.id)
                .offset((page - 1) * size)
                .limit(size)
            )
            .scalars()
            .all()
        )
        items = [_project_model(row) for row in rows]
    return ProjectPage(items=items, page=page, size=size, total=total)


@router.post(
    "/projects",
    response_model=ProjectModel,
    status_code=201,
    operation_id="createProject",
)
def create_project(
    body: ProjectCreate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ProjectModel:
    authorize(current, "create", None)
    if current.user_id is None:
        raise NexusError("UNAUTHORIZED", "user principal required")

    if body.confidentiality is not None and body.confidentiality.root == "restricted":
        raise NexusError("NOT_IMPLEMENTED", "restricted projects are not implemented in M1")
    exchange = body.exchange.root
    if exchange in ("bse", "hkex"):
        raise NexusError("NOT_IMPLEMENTED", f"{exchange} projects are not implemented in M1")

    with session_scope(current.org_id) as session:
        group = session.execute(
            select(ProjectGroup).where(
                ProjectGroup.id == body.group_id,
                ProjectGroup.org_id == current.org_id,
                ProjectGroup.is_deleted == 0,
            )
        ).scalar_one_or_none()
    if group is None:
        raise NexusError("FORBIDDEN", "project group not found in your organisation")
    if group.code not in current.group_codes:
        raise NexusError("FORBIDDEN", "project group is not one of your groups")

    issuer_key = f"{exchange}:{body.external_ref}"
    exists, visible_id = _find_duplicate(current, issuer_key)
    if exists:
        _raise_project_exists(visible_id)

    with Internal(current) as internal:
        issuer = internal.ingest.get_issuer(Exchange(exchange), body.external_ref)
        try:
            project = _insert_project(current, body, group.id, issuer_key, issuer)
        except IntegrityError:
            # Lost a race against another request for the same issuer (projects_issuer_uq).
            exists, visible_id = _find_duplicate(current, issuer_key)
            if not exists:  # pragma: no cover - the unique violation implies the row exists
                raise
            _raise_project_exists(visible_id)
        accepted = internal.agent.start_run(project.id)

    if accepted.project_id != project.id:
        raise NexusError("UPSTREAM_UNAVAILABLE", "agent accepted a different project")

    # The gateway owns neither the run number nor the project status after handing the run to agent.
    # Re-read the row so the response reflects whatever the owning service committed.
    with session_scope(current.org_id) as session:
        row = session.get(Project, project.id)
        assert row is not None  # just committed
        project = row
    return _project_model(project)


def _insert_project(
    principal: Principal,
    body: ProjectCreate,
    group_id: uuid.UUID,
    issuer_key: str,
    issuer: Any,
) -> Project:
    actor = _actor(principal)
    exchange = body.exchange.root
    title = (body.title or issuer.name)[:200]
    with session_scope(principal.org_id) as session:
        project = Project(
            org_id=principal.org_id,
            group_id=group_id,
            scenario="cn_ipo",
            exchange=exchange,
            board=issuer.board.root,
            external_ref=body.external_ref,
            issuer_key=issuer_key,
            title=title,
            confidentiality="normal",
            status="created",
            created_by=actor,
            updated_by=actor,
        )
        session.add(project)
        session.flush()
        session.add(
            ProjectMember(
                org_id=principal.org_id,
                project_id=project.id,
                user_id=principal.user_id,
                member_role="analyst",
                created_by=actor,
                updated_by=actor,
            )
        )
        _audit(session, principal, "project.create", "project", project.id, issuer_key=issuer_key)
        session.flush()
    return project


def _project_counts(session: Any, project: Project) -> dict[str, int]:
    document_ids = select(ProjectDocument.document_id).where(
        ProjectDocument.project_id == project.id,
        ProjectDocument.is_deleted == 0,
    )

    def count(stmt: Any) -> int:
        return int(session.execute(stmt).scalar_one())

    documents = count(
        select(func.count())
        .select_from(Document)
        .where(Document.id.in_(document_ids), Document.is_deleted == 0)
    )
    documents_parsed = count(
        select(func.count())
        .select_from(Document)
        .where(
            Document.id.in_(document_ids),
            Document.is_deleted == 0,
            Document.parse_status == "parsed",
        )
    )
    documents_extracted = count(
        select(func.count(func.distinct(ExtractionRun.document_id))).where(
            ExtractionRun.project_id == project.id,
            ExtractionRun.is_deleted == 0,
            ExtractionRun.status == "succeeded",
        )
    )
    facts = count(
        select(func.count()).select_from(Fact).where(Fact.document_id.in_(document_ids), Fact.is_deleted == 0)
    )
    flag_clauses = [Flag.project_id == project.id, Flag.is_deleted == 0]
    flags_total = count(select(func.count()).select_from(Flag).where(*flag_clauses))
    flags_open = count(
        select(func.count()).select_from(Flag).where(*flag_clauses, Flag.review_status == "open")
    )
    flags_unacknowledged = count(
        select(func.count())
        .select_from(Flag)
        .where(
            *flag_clauses,
            Flag.outcome == "data_insufficient",
            Flag.review_status == "open",
        )
    )
    tasks_failed = count(
        select(func.count())
        .select_from(PipelineTask)
        .where(
            PipelineTask.project_id == project.id,
            PipelineTask.is_deleted == 0,
            PipelineTask.status.in_(("failed", "dead")),
        )
    )

    entity_ids = _project_entity_ids(session, project)
    candidates_pending = 0
    if entity_ids:
        linked = select(EntityLink.id).where(
            EntityLink.candidate_id == EntityCandidate.id,
            EntityLink.is_deleted == 0,
        )
        candidates_pending = count(
            select(func.count())
            .select_from(EntityCandidate)
            .where(
                EntityCandidate.is_deleted == 0,
                or_(
                    EntityCandidate.entity_a_id.in_(entity_ids),
                    EntityCandidate.entity_b_id.in_(entity_ids),
                ),
                ~linked.exists(),
            )
        )

    return {
        "documents": documents,
        "documents_parsed": documents_parsed,
        "documents_extracted": documents_extracted,
        "facts": facts,
        "flags_open": flags_open,
        "flags_total": flags_total,
        "flags_unacknowledged": flags_unacknowledged,
        "candidates_pending": candidates_pending,
        "tasks_failed": tasks_failed,
    }


@router.get(
    "/projects/{project_id}",
    response_model=ProjectDetail,
    operation_id="getProject",
)
def get_project(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ProjectDetail:
    project = load_project(project_id, current)
    with session_scope(current.org_id) as session:
        counts = _project_counts(session, project)
    return ProjectDetail.model_validate(
        {**_project_dict(project), "issuer_entity_id": project.issuer_entity_id, "counts": counts}
    )


@router.delete(
    "/projects/{project_id}",
    status_code=204,
    operation_id="deleteProject",
)
def delete_project(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> Response:
    project = load_project(project_id, current)
    authorize(current, "manage_members", project)

    with session_scope(current.org_id) as session:
        active_run = session.execute(
            select(ProjectRun.id)
            .where(
                ProjectRun.project_id == project.id,
                ProjectRun.is_deleted == 0,
                ProjectRun.status.in_(_ACTIVE_RUN_STATUSES),
            )
            .limit(1)
        ).scalar_one_or_none()
        if active_run is not None:
            raise NexusError("PIPELINE_RUNNING", "a run is still active for this project")

        has_reviews = session.execute(
            select(Review.id).where(Review.project_id == project.id).limit(1)
        ).scalar_one_or_none()
        if has_reviews is not None:
            raise NexusError(
                "PROJECT_HAS_REVIEWS",
                "projects with review records cannot be deleted",
            )

        row = session.get(Project, project.id)
        assert row is not None  # load_project() just read it
        row.is_deleted = 1
        row.updated_by = _actor(current)
        _audit(session, current, "project.delete", "project", project.id)
    return Response(status_code=204)


@router.post(
    "/projects/{project_id}/runs",
    response_model=RunAccepted,
    status_code=202,
    operation_id="startRun",
)
def start_run(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> RunAccepted:
    project = load_project(project_id, current)
    authorize(current, "run", project)
    if project.status not in _RUNNABLE_STATUSES:
        raise NexusError(
            "INVALID_PROJECT_STATE",
            f"cannot start a run from status {project.status}",
        )
    with Internal(current) as internal:
        return internal.agent.start_run(project.id)


@router.post(
    "/projects/{project_id}/runs/current:cancel",
    response_model=RunAccepted,
    status_code=202,
    operation_id="cancelRun",
)
def cancel_run(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> RunAccepted:
    project = load_project(project_id, current)
    authorize(current, "run", project)
    actor = _actor(current)

    with session_scope(current.org_id) as session:
        run = session.execute(
            select(ProjectRun)
            .where(
                ProjectRun.project_id == project.id,
                ProjectRun.is_deleted == 0,
                ProjectRun.status.in_(_ACTIVE_RUN_STATUSES),
            )
            .with_for_update()
        ).scalar_one_or_none()
        if run is None:
            raise NexusError("NO_ACTIVE_RUN", "there is no active run to cancel")

        status_now = project.status
        if status_now != "partial" and "partial" not in ALLOWED.get(status_now, set()):
            raise NexusError(
                "INVALID_PROJECT_STATE",
                f"cannot cancel a run while the project is {status_now}",
            )

        run.status = "cancelled"
        run.finished_at = datetime.now(UTC)
        run.updated_by = actor

        session.execute(
            update(PipelineTask)
            .where(
                PipelineTask.project_id == project.id,
                PipelineTask.is_deleted == 0,
                PipelineTask.status.in_(("queued", "running")),
            )
            .values(status="cancelled", updated_by=actor)
        )
        _audit(session, current, "project.run.cancel", "project_run", run.id)
        run_no = run.run_no

    if status_now != "partial":
        with task_context(current.org_id, actor, project_id=project.id):
            moved = transition(project.id, status_now, "partial", reason="run cancelled")
        if not moved:
            # Somebody else advanced the project first; only "already partial" is an acceptable outcome.
            with session_scope(current.org_id) as session:
                refreshed = session.get(Project, project.id)
            if refreshed is None or refreshed.status != "partial":
                raise NexusError(
                    "INVALID_PROJECT_STATE",
                    "project state changed while cancelling the run",
                )

    with session_scope(current.org_id) as session:
        final = session.get(Project, project.id)
        assert final is not None  # load_project() just read it
        final_status = final.status

    return RunAccepted.model_validate({"project_id": project.id, "run_no": run_no, "status": final_status})


def _is_project_creator(project: Project, user_id: uuid.UUID) -> bool:
    return project.created_by == f"user:{user_id}"


def _has_member_role(session: Any, project_id: uuid.UUID, user_id: uuid.UUID, role: str) -> bool:
    found = session.execute(
        select(ProjectMember.id)
        .where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == user_id,
            ProjectMember.member_role == role,
            ProjectMember.is_deleted == 0,
        )
        .limit(1)
    ).scalar_one_or_none()
    return found is not None


@router.post(
    "/projects/{project_id}/review:complete",
    response_model=RunAccepted,
    status_code=202,
    operation_id="completeReview",
)
def complete_review(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> RunAccepted:
    project = load_project(project_id, current)
    authorize(current, "review", project)
    if current.user_id is not None:
        with session_scope(current.org_id) as session:
            creator_side = _is_project_creator(project, current.user_id)
            analyst_side = _has_member_role(session, project.id, current.user_id, "analyst")
        if creator_side or analyst_side:
            raise NexusError(
                "SELF_REVIEW_FORBIDDEN",
                "a project creator or analyst cannot complete the review of the same project",
            )
    with Internal(current) as internal:
        return internal.agent.complete_review(project.id)


@router.get(
    "/projects/{project_id}/members",
    response_model=list[ProjectMemberModel],
    operation_id="listProjectMembers",
)
def list_project_members(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> list[ProjectMemberModel]:
    project = load_project(project_id, current)
    with session_scope(current.org_id) as session:
        rows = session.execute(
            select(ProjectMember, User.display_name)
            .join(User, User.id == ProjectMember.user_id)
            .where(
                ProjectMember.project_id == project.id,
                ProjectMember.is_deleted == 0,
                User.is_deleted == 0,
            )
            .order_by(ProjectMember.created_at, ProjectMember.id)
        ).all()
        return [_member_model(member, display_name) for member, display_name in rows]


def _member_model(member: ProjectMember, display_name: str) -> ProjectMemberModel:
    return ProjectMemberModel.model_validate(
        {
            "id": member.id,
            "user_id": member.user_id,
            "display_name": display_name,
            "member_role": member.member_role,
            "created_at": member.created_at,
        }
    )


@router.post(
    "/projects/{project_id}/members",
    response_model=ProjectMemberModel,
    status_code=201,
    operation_id="addProjectMember",
)
def add_project_member(
    project_id: uuid.UUID,
    body: ProjectMemberCreate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ProjectMemberModel:
    project = load_project(project_id, current)
    authorize(current, "manage_members", project)
    role = body.member_role.root
    actor = _actor(current)

    with session_scope(current.org_id) as session:
        user = session.execute(
            select(User).where(
                User.id == body.user_id,
                User.org_id == current.org_id,
                User.is_deleted == 0,
            )
        ).scalar_one_or_none()
        if user is None:
            raise NexusError("USER_NOT_FOUND", "user not found in this organisation")

        if role == "reviewer":
            if _is_project_creator(project, body.user_id) or _has_member_role(
                session, project.id, body.user_id, "analyst"
            ):
                raise NexusError(
                    "SELF_REVIEW_FORBIDDEN",
                    "a project creator or analyst cannot be a reviewer of the same project",
                )
        elif _has_member_role(session, project.id, body.user_id, "reviewer"):
            raise NexusError(
                "SELF_REVIEW_FORBIDDEN",
                "a project reviewer cannot be an analyst of the same project",
            )

        existing = session.execute(
            select(ProjectMember.id)
            .where(
                ProjectMember.project_id == project.id,
                ProjectMember.user_id == body.user_id,
                ProjectMember.member_role == role,
                ProjectMember.is_deleted == 0,
            )
            .limit(1)
        ).scalar_one_or_none()
        if existing is not None:
            raise NexusError("MEMBER_EXISTS", "member already has this role")

        member = ProjectMember(
            org_id=current.org_id,
            project_id=project.id,
            user_id=body.user_id,
            member_role=role,
            created_by=actor,
            updated_by=actor,
        )
        session.add(member)
        session.flush()
        session.refresh(member)
        _audit(
            session,
            current,
            "project.member.add",
            "project_member",
            member.id,
            user_id=str(body.user_id),
            member_role=role,
        )
        return _member_model(member, user.display_name)


@router.delete(
    "/projects/{project_id}/members/{member_id}",
    status_code=204,
    operation_id="removeProjectMember",
)
def remove_project_member(
    project_id: uuid.UUID,
    member_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> Response:
    project = load_project(project_id, current)
    authorize(current, "manage_members", project)

    with session_scope(current.org_id) as session:
        member = session.execute(
            select(ProjectMember).where(
                ProjectMember.id == member_id,
                ProjectMember.project_id == project.id,
                ProjectMember.is_deleted == 0,
            )
        ).scalar_one_or_none()
        if member is None:
            raise NexusError("MEMBER_NOT_FOUND", "member not found")
        if project.created_by == f"user:{member.user_id}":
            raise NexusError("FORBIDDEN", "the project creator cannot be removed")

        member.is_deleted = 1
        member.updated_by = _actor(current)
        _audit(session, current, "project.member.remove", "project_member", member.id)
    return Response(status_code=204)


@router.get(
    "/projects/{project_id}/history",
    response_model=list[StatusChange],
    operation_id="getProjectHistory",
)
def get_project_history(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> list[StatusChange]:
    project = load_project(project_id, current)
    with session_scope(current.org_id) as session:
        rows = list(
            session.execute(
                select(ProjectStatusChange)
                .where(ProjectStatusChange.project_id == project.id)
                .order_by(ProjectStatusChange.created_at, ProjectStatusChange.id)
            )
            .scalars()
            .all()
        )
        return [
            StatusChange.model_validate(
                {
                    "from_status": row.from_status,
                    "to_status": row.to_status,
                    "reason": row.reason,
                    "actor": row.created_by,
                    "created_at": row.created_at,
                }
            )
            for row in rows
        ]


def _task_model(session: Any, task: PipelineTask) -> PipelineTaskModel:
    document: dict[str, Any] | None = None
    if task.document_id is not None:
        doc = session.get(Document, task.document_id)
        if doc is not None and doc.is_deleted == 0:
            document = {"id": doc.id, "title": doc.title}
    return PipelineTaskModel.model_validate(
        {
            "id": task.id,
            "run_no": task.run_no,
            "step": task.step,
            "document": document,
            "error_code": task.error_code,
            "task_key": task.task_key,
            "status": task.status,
            "attempts": task.attempts,
            "last_error": task.last_error,
            "started_at": task.started_at,
            "finished_at": task.finished_at,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
        }
    )


@router.get(
    "/projects/{project_id}/tasks",
    response_model=list[PipelineTaskModel],
    operation_id="listPipelineTasks",
)
def list_pipeline_tasks(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
    status: Annotated[TaskStatusName | None, Query()] = None,
) -> list[PipelineTaskModel]:
    project = load_project(project_id, current)
    clauses: list[Any] = [
        PipelineTask.project_id == project.id,
        PipelineTask.is_deleted == 0,
    ]
    if status is not None:
        clauses.append(PipelineTask.status == status)
    with session_scope(current.org_id) as session:
        rows = list(
            session.execute(
                select(PipelineTask).where(*clauses).order_by(PipelineTask.created_at, PipelineTask.id)
            )
            .scalars()
            .all()
        )
        return [_task_model(session, row) for row in rows]


@router.post(
    "/projects/{project_id}/tasks/{task_id}:retry",
    response_model=PipelineTaskModel,
    status_code=202,
    operation_id="retryPipelineTask",
)
def retry_pipeline_task(
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> PipelineTaskModel:
    project = load_project(project_id, current)
    authorize(current, "retry_task", project)
    task = load_in_project(project, "task", task_id)
    if task.status not in _RETRYABLE_TASK_STATUSES:
        raise NexusError("INVALID_TASK_STATE", f"cannot retry a {task.status} task")
    actor = _actor(current)

    with session_scope(current.org_id) as session:
        row = session.get(PipelineTask, task.id)
        assert row is not None  # load_in_project() just read it
        row.is_deleted = 1
        row.updated_by = actor
        session.flush()

        replacement = PipelineTask(
            org_id=current.org_id,
            project_id=project.id,
            run_no=row.run_no,
            step=row.step,
            task_key=row.task_key,
            status="queued",
            attempts=0,
            document_id=row.document_id,
            created_by=actor,
            updated_by=actor,
        )
        session.add(replacement)
        session.flush()
        session.refresh(replacement)
        _audit(
            session,
            current,
            "project.task.retry",
            "pipeline_task",
            replacement.id,
            previous_task_id=str(row.id),
        )
        return _task_model(session, replacement)


@router.post(
    "/projects/{project_id}/tasks/{task_id}:skip",
    response_model=PipelineTaskModel,
    operation_id="skipPipelineTask",
)
def skip_pipeline_task(
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    body: ReasonBody,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> PipelineTaskModel:
    project = load_project(project_id, current)
    authorize(current, "retry_task", project)
    task = load_in_project(project, "task", task_id)
    if task.status not in _RETRYABLE_TASK_STATUSES:
        raise NexusError("INVALID_TASK_STATE", f"cannot skip a {task.status} task")
    actor = _actor(current)

    with session_scope(current.org_id) as session:
        row = session.get(PipelineTask, task.id)
        assert row is not None  # load_in_project() just read it
        row.status = "skipped"
        row.updated_by = actor
        _audit(
            session,
            current,
            "project.task.skip",
            "pipeline_task",
            row.id,
            reason=body.reason,
        )
        session.flush()
        return _task_model(session, row)


@router.get(
    "/projects/{project_id}/issues",
    response_model=ProjectIssues,
    operation_id="getProjectIssues",
)
def get_project_issues(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ProjectIssues:
    project = load_project(project_id, current)

    with session_scope(current.org_id) as session:
        tasks = list(
            session.execute(
                select(PipelineTask)
                .where(
                    PipelineTask.project_id == project.id,
                    PipelineTask.is_deleted == 0,
                    PipelineTask.status.in_(("failed", "dead", "skipped")),
                )
                .order_by(PipelineTask.created_at, PipelineTask.id)
            )
            .scalars()
            .all()
        )
        failed_tasks = [_task_model(session, task) for task in tasks if task.status in ("failed", "dead")]
        skipped_tasks = [_task_model(session, task) for task in tasks if task.status == "skipped"]

        attention_rows = session.execute(
            select(Document.id, Document.title, func.count(Page.id))
            .join(ProjectDocument, ProjectDocument.document_id == Document.id)
            .join(Page, Page.document_id == Document.id)
            .where(
                ProjectDocument.project_id == project.id,
                ProjectDocument.is_deleted == 0,
                Document.is_deleted == 0,
                Page.is_deleted == 0,
                Page.status != "ok",
            )
            .group_by(Document.id, Document.title)
            .order_by(Document.title, Document.id)
        ).all()
        pages_needing_attention = [
            {"document": {"id": document_id, "title": title}, "count": int(count)}
            for document_id, title, count in attention_rows
        ]

        latest_run = session.execute(
            select(ProjectRun)
            .where(ProjectRun.project_id == project.id, ProjectRun.is_deleted == 0)
            .order_by(ProjectRun.run_no.desc())
            .limit(1)
        ).scalar_one_or_none()
        raw_reasons = latest_run.degrade_reasons if latest_run is not None else []
        degrade_reasons = []
        for reason in raw_reasons or []:
            try:
                degrade_reasons.append(DegradeReason.model_validate(reason))
            except ValueError:  # pragma: no cover - malformed row written by an older build
                continue

    return ProjectIssues.model_validate(
        {
            "completeness": project.completeness,
            "missing_documents": [],
            "failed_tasks": failed_tasks,
            "skipped_tasks": skipped_tasks,
            "pages_needing_attention": pages_needing_attention,
            "degrade_reasons": degrade_reasons,
        }
    )


__all__ = ["router"]
