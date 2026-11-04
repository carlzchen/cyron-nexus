"""Agent service: startRun, review:complete and rerun-rules (contracts/internal.yaml).

The router layer only parses/validates HTTP; all state changes live here:

* ``start_run`` locks the project row, inserts exactly one active ``project_runs`` row (the partial
  unique index is the final backstop) and only then dispatches ``agent.run_project``;
* ``complete_review`` enforces the review prerequisites before writing the ``complete_review``
  review record and dispatching ``agent.resume_project``;
* ``rerun_rules`` moves ``reviewing -> ruling -> reviewing`` around the synchronous rules call.
"""

from __future__ import annotations

import uuid
from typing import Any

from loguru import logger
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from nexus_common import projects
from nexus_common.auth import Principal, encode_principal_header
from nexus_common.context import task_context, trace_id_var
from nexus_common.db import session_scope
from nexus_common.errors import NexusError, TransientError
from nexus_common.http import client, outbound_principal
from nexus_common.models import (
    Document,
    EntityCandidate,
    EntityLink,
    Fact,
    Flag,
    Project,
    ProjectDocument,
    ProjectRun,
    Review,
)
from nexus_common.tasks import run_step
from nexus_common.ubo_status import PENDING_PRIVATE_REVIEW, private_documents_ready
from nexus_contracts.generated.internal import (
    ProjectStatus,
    RuleRunRequest,
    RuleRunResult,
    RunAccepted,
    UboRunRequest,
    UboRunResult,
)

#: Statuses from which a new run may be started (openapi.yaml#/projects/{project_id}/runs).
STARTABLE_STATUSES = frozenset({"created", "partial", "done", "failed"})
ACTIVE_RUN_STATUSES = ("running", "interrupted")
#: A rule run makes one graph query per target; with registry shareholders it exceeds the 60 s default.
RULES_HTTP_TIMEOUT_S = 900.0

RULE_SET_BY_SCENARIO: dict[str, tuple[str, ...]] = {
    "cn_ipo": ("cn_ipo",),
    "hk_ipo": ("hk_14a", "hk_cornerstone"),  # connected persons (Ch.14A) and cornerstone independence
    "kyb": ("kyb_ubo",),
}

#: Supplemental ruleset for projects that embed private (uploaded) material (contracts/rulesets/cn_private.yaml).
PRIVATE_RULE_SET = "cn_private"


def has_private_documents(session: Any, project_id: uuid.UUID) -> bool:
    """True when the project links at least one org-owned (uploaded) document.

    ``documents.org_id IS NULL`` marks public exchange documents; ``NOT NULL`` marks private uploads
    (data-model.md#documents).
    """
    statement = (
        select(ProjectDocument.id)
        .join(Document, Document.id == ProjectDocument.document_id)
        .where(
            ProjectDocument.project_id == project_id,
            ProjectDocument.is_deleted == 0,
            Document.is_deleted == 0,
            Document.org_id.is_not(None),
        )
        .limit(1)
    )
    return session.execute(statement).first() is not None


def rule_set_codes(session: Any, project_id: uuid.UUID, scenario: str) -> list[str]:
    """Rulesets to run for one project: the scenario ruleset first, then ``cn_private`` if applicable."""
    codes = list(RULE_SET_BY_SCENARIO.get(scenario, ("cn_ipo",)))
    if has_private_documents(session, project_id):
        codes.append(PRIVATE_RULE_SET)
    return codes


# --------------------------------------------------------------------------- dispatch (patchable)


def dispatch_run(
    *,
    org_id: uuid.UUID,
    actor: str,
    project_id: uuid.UUID,
    run_no: int,
    trace_id: str,
) -> str:
    """Send ``agent.run_project`` to the agent_run queue. Tests replace this function."""
    from nexus_agent.tasks import run_project

    async_result = run_project.apply_async(
        kwargs={
            "org_id": str(org_id),
            "actor": actor,
            "project_id": str(project_id),
            "run_no": run_no,
            "trace_id": trace_id,
        },
        queue="agent_run",
    )
    return str(async_result.id or "")


def dispatch_resume(
    *,
    org_id: uuid.UUID,
    actor: str,
    project_id: uuid.UUID,
    run_no: int,
    resume_seq: int,
    resume: dict[str, Any],
    trace_id: str,
) -> str:
    """Send ``agent.resume_project`` to the agent_control queue. Tests replace this function."""
    from nexus_agent.tasks import resume_project

    async_result = resume_project.apply_async(
        kwargs={
            "org_id": str(org_id),
            "actor": actor,
            "project_id": str(project_id),
            "run_no": run_no,
            "resume_seq": resume_seq,
            "resume": resume,
            "trace_id": trace_id,
        },
        queue="agent_control",
    )
    return str(async_result.id or "")


# --------------------------------------------------------------------------- startRun


def start_run(principal: Principal, project_id: uuid.UUID) -> RunAccepted:
    """Create the next project run and dispatch the graph.

    The ``SELECT ... FOR UPDATE`` on the project serialises concurrent calls; the partial unique
    index ``project_runs_active_uq`` (data-model.md#project_runs) is the final backstop.
    """
    org_id = principal.org_id
    try:
        with session_scope(org_id) as session:
            project = session.execute(
                select(Project).where(Project.id == project_id, Project.is_deleted == 0).with_for_update()
            ).scalar_one_or_none()
            if project is None:
                raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")
            if project.status not in STARTABLE_STATUSES:
                raise NexusError("INVALID_PROJECT_STATE", f"project status is {project.status}")

            active = session.execute(
                select(ProjectRun.id).where(
                    ProjectRun.project_id == project_id,
                    ProjectRun.status.in_(ACTIVE_RUN_STATUSES),
                    ProjectRun.is_deleted == 0,
                )
            ).scalar_one_or_none()
            if active is not None:
                raise NexusError("PIPELINE_RUNNING", "a run is already active for this project")

            run_no = int(project.current_run_no) + 1
            project.current_run_no = run_no
            if project.status_reason == "任务启动状态未确认，请在项目中查看或重试":
                project.status_reason = None
            project.updated_by = principal.actor
            run = ProjectRun(
                org_id=org_id,
                project_id=project_id,
                run_no=run_no,
                status="running",
                created_by=principal.actor,
                updated_by=principal.actor,
            )
            session.add(run)
            session.flush()
            run_id = run.id
            project_status = project.status
    except IntegrityError as exc:  # concurrent insert that got past the row lock
        raise NexusError("PIPELINE_RUNNING", "a run is already active for this project") from exc

    trace_id = trace_id_var.get()
    try:
        celery_id = dispatch_run(
            org_id=org_id,
            actor=principal.actor,
            project_id=project_id,
            run_no=run_no,
            trace_id=trace_id,
        )
    except Exception:
        logger.exception("could not dispatch agent.run_project for {}", project_id)
        with session_scope(org_id) as session:
            session.execute(
                update(ProjectRun)
                .where(ProjectRun.id == run_id)
                .values(status="failed", updated_by=principal.actor)
            )
        raise

    with session_scope(org_id) as session:
        session.execute(
            update(ProjectRun)
            .where(ProjectRun.id == run_id)
            .values(celery_id=celery_id, updated_by=principal.actor)
        )
    return RunAccepted(
        project_id=project_id,
        run_no=run_no,
        status=ProjectStatus.model_validate(project_status),
    )


# --------------------------------------------------------------------------- review:complete


def _pending_candidate_count(session: Any, project_id: uuid.UUID) -> int:
    """Candidates touching one of the project's fact entities that have no conclusion yet."""
    subject_ids = (
        select(Fact.subject_entity_id.label("entity_id"))
        .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
        .where(
            ProjectDocument.project_id == project_id,
            ProjectDocument.is_deleted == 0,
            Fact.is_deleted == 0,
            Fact.subject_entity_id.is_not(None),
        )
        .union(
            select(Fact.object_entity_id.label("entity_id"))
            .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
            .where(
                ProjectDocument.project_id == project_id,
                ProjectDocument.is_deleted == 0,
                Fact.is_deleted == 0,
                Fact.object_entity_id.is_not(None),
            )
        )
    )
    confirmed = select(EntityLink.candidate_id).where(EntityLink.is_deleted == 0)
    dismissed = select(Review.target_id).where(
        Review.target_type == "entity_candidate",
        Review.decision == "dismiss",
    )
    statement = (
        select(func.count())
        .select_from(EntityCandidate)
        .where(
            EntityCandidate.is_deleted == 0,
            or_(
                EntityCandidate.entity_a_id.in_(subject_ids),
                EntityCandidate.entity_b_id.in_(subject_ids),
            ),
            EntityCandidate.id.not_in(confirmed),
            EntityCandidate.id.not_in(dismissed),
        )
    )
    return int(session.execute(statement).scalar_one())


def complete_review(principal: Principal, project_id: uuid.UUID) -> RunAccepted:
    """Validate the review prerequisites, record the completion, then resume the graph."""
    if principal.user_id is None:
        raise NexusError("FORBIDDEN", "review completion needs a reviewer identity")

    org_id = principal.org_id
    with session_scope(org_id) as session:
        project = session.execute(
            select(Project).where(Project.id == project_id, Project.is_deleted == 0).with_for_update()
        ).scalar_one_or_none()
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")
        if project.status != "reviewing":
            raise NexusError("INVALID_PROJECT_STATE", f"project status is {project.status}")
        if project.scenario == "kyb" and (
            PENDING_PRIVATE_REVIEW in (project.status_reason or "")
            or not private_documents_ready(session, project_id)
        ):
            raise NexusError("INVALID_PROJECT_STATE", "私有资料尚未完成处理和重新核对，无法完成复核")

        run = (
            session.execute(
                select(ProjectRun)
                .where(
                    ProjectRun.project_id == project_id,
                    ProjectRun.status == "interrupted",
                    ProjectRun.is_deleted == 0,
                )
                .order_by(ProjectRun.run_no.desc())
                .with_for_update()
            )
            .scalars()
            .first()
        )
        if run is None:
            raise NexusError("INVALID_PROJECT_STATE", "no interrupted run to resume")

        # The project row lock above serialises concurrent double-clicks; a completion review
        # recorded after this run started makes the second call a conflict instead of dispatching
        # resume twice.  reviews has no run_no, so started_at ties the record to this run.
        already_completed = session.execute(
            select(Review.id)
            .where(
                Review.project_id == project_id,
                Review.target_type == "project",
                Review.target_id == project_id,
                Review.decision == "complete_review",
                Review.created_at >= run.started_at,
            )
            .limit(1)
        ).first()
        if already_completed is not None:
            raise NexusError("INVALID_PROJECT_STATE", "review completion was already submitted")

        open_flags = int(
            session.execute(
                select(func.count())
                .select_from(Flag)
                .where(
                    Flag.project_id == project_id,
                    Flag.is_deleted == 0,
                    Flag.review_status == "open",
                )
            ).scalar_one()
        )
        if open_flags:
            raise NexusError("OPEN_FLAGS_REMAIN", f"{open_flags} open flags remain")

        pending = _pending_candidate_count(session, project_id)
        if pending:
            raise NexusError("PENDING_CANDIDATES_REMAIN", f"{pending} pending candidates remain")

        session.add(
            Review(
                org_id=org_id,
                project_id=project_id,
                target_type="project",
                target_id=project_id,
                decision="complete_review",
                reason="review completed",
                reviewer_id=principal.user_id,
                created_by=principal.actor,
            )
        )
        session.flush()
        resume_seq = int(
            session.execute(
                select(func.count())
                .select_from(Review)
                .where(
                    Review.project_id == project_id,
                    Review.target_type == "project",
                    Review.decision == "complete_review",
                )
            ).scalar_one()
        )
        run_no = int(run.run_no)
        project_status = project.status

    dispatch_resume(
        org_id=org_id,
        actor=principal.actor,
        project_id=project_id,
        run_no=run_no,
        resume_seq=max(resume_seq, 1),
        resume={"action": "review_complete"},
        trace_id=trace_id_var.get(),
    )
    return RunAccepted(
        project_id=project_id,
        run_no=run_no,
        status=ProjectStatus.model_validate(project_status),
    )


# --------------------------------------------------------------------------- rerun-rules


def _call_rules(principal: Principal, project_id: uuid.UUID, rule_set_code: str) -> RuleRunResult:
    """Synchronous rules POST; tests replace this function with a fake."""
    body = RuleRunRequest(project_id=project_id, rule_set_code=rule_set_code, rule_ids=None)  # type: ignore[arg-type]
    with client("rules", read_timeout_s=RULES_HTTP_TIMEOUT_S) as http:
        with outbound_principal(lambda: encode_principal_header(principal)):
            response = http.post(
                "/internal/rules/runs",
                json=body.model_dump(mode="json"),
            )
    if response.status_code == 404:
        raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")
    if response.status_code >= 400:
        raise NexusError("INTERNAL_ERROR", f"rules service returned {response.status_code}")
    return RuleRunResult.model_validate(response.json())


def _call_kyb_ubo(principal: Principal, project_id: uuid.UUID) -> UboRunResult:
    """Refresh the persisted beneficial-owner calculation alongside KYB rule flags."""
    body = UboRunRequest(project_id=project_id, entity_id=None, rule_ids=None, persist=True)
    with (
        client("rules", read_timeout_s=RULES_HTTP_TIMEOUT_S) as http,
        outbound_principal(lambda: encode_principal_header(principal)),
    ):
        response = http.post("/internal/rules/ubo", json=body.model_dump(mode="json"))
    if response.status_code >= 400:
        raise NexusError("INTERNAL_ERROR", f"UBO calculation returned {response.status_code}")
    return UboRunResult.model_validate(response.json())


def refresh_private_kyb(
    principal: Principal, project_id: uuid.UUID, run_no: int, trace_id: str
) -> dict[str, str]:
    """Rebuild KYB inputs in order; retain the review marker until atomic clearance exists."""
    org_id = principal.org_id
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        if project is None or project.is_deleted:
            raise NexusError("PROJECT_NOT_FOUND", "project not found")
        if project.scenario != "kyb":
            raise NexusError("INVALID_PROJECT_STATE", "项目不是 KYB 项目")
        if project.status != "reviewing":
            raise TransientError("项目尚未进入 KYB 复核阶段，稍后重试")
        if not private_documents_ready(session, project_id):
            raise TransientError("私有资料尚未全部处理完成，稍后重试")
        run_no = max(int(project.current_run_no), 1)
    with task_context(org_id, principal.actor, trace_id=trace_id, project_id=project_id):
        if not projects.transition(project_id, "reviewing", "ruling"):
            raise TransientError("项目正在重算，稍后重试")
        try:
            kwargs = {
                "org_id": str(org_id),
                "actor": principal.actor,
                "project_id": str(project_id),
                "run_no": run_no,
                "trace_id": trace_id,
            }
            run_step("extract.resolve_project", kwargs, 1200)
            run_step("graph.build_project", kwargs, 1200)
            result = _call_rules(principal, project_id, "kyb_ubo")
            if result.status != "succeeded":
                raise NexusError("INTERNAL_ERROR", "KYB 规则重算失败")
            _call_kyb_ubo(principal, project_id)
            private_result = _call_rules(principal, project_id, PRIVATE_RULE_SET)
            if private_result.status != "succeeded":
                raise NexusError("INTERNAL_ERROR", "私有资料规则重算失败")
            return {"status": "refreshed"}
        finally:
            projects.transition(project_id, "ruling", "reviewing")


def rerun_rules(principal: Principal, project_id: uuid.UUID) -> RuleRunResult:
    """Run rules synchronously while the project is reviewing (reviewing -> ruling -> reviewing).

    The scenario ruleset runs first; when the project has private material, ``cn_private`` runs after
    it. The response (contracts/openapi.yaml#/RuleRunResult is a single run) is the scenario result,
    so a failed supplemental ruleset never masks it (T97).
    """
    org_id = principal.org_id
    with session_scope(org_id) as session:
        project = session.execute(
            select(Project).where(Project.id == project_id, Project.is_deleted == 0)
        ).scalar_one_or_none()
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")
        if project.status == "ruling":
            raise NexusError("RULES_RERUNNING", "rules are already being re-run")
        if project.status != "reviewing":
            raise NexusError("INVALID_PROJECT_STATE", f"project status is {project.status}")
        scenario = project.scenario
        codes = rule_set_codes(session, project_id, scenario)

    with task_context(org_id, principal.actor, trace_id=trace_id_var.get(), project_id=project_id):
        if not projects.transition(project_id, "reviewing", "ruling"):
            raise NexusError("RULES_RERUNNING", "rules are already being re-run")
        try:
            result = _call_rules(principal, project_id, codes[0])
            if scenario == "kyb":
                _call_kyb_ubo(principal, project_id)
            for code in codes[1:]:
                try:
                    _call_rules(principal, project_id, code)
                except Exception as exc:
                    logger.warning(
                        "rerun-rules {}: supplemental ruleset {} failed: {}: {}",
                        project_id,
                        code,
                        type(exc).__name__,
                        exc,
                    )
            return result
        finally:
            projects.transition(project_id, "ruling", "reviewing")


__all__ = [
    "complete_review",
    "dispatch_resume",
    "dispatch_run",
    "has_private_documents",
    "rerun_rules",
    "rule_set_codes",
    "start_run",
]
