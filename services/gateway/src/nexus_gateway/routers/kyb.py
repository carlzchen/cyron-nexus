"""KYB projects and beneficial-owner results (contracts/openapi.yaml tags: kyb).

UBO computation is owned by the rules service (`POST /internal/rules/ubo`); the gateway creates the KYB
project, enforces the analyst/group rules and reads the persisted ``ubo_results`` projection (A6).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Query
from loguru import logger
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Entity, Project, ProjectGroup, ProjectMember, RuleRun, UboResult
from nexus_common.ubo_status import (
    PENDING_PRIVATE_REVIEW,
    latest_project_run,
    private_documents_ready,
    private_evidence_newer,
    ubo_result_is_current,
)
from nexus_contracts.generated.api import (
    KybCompanySearchRequest,
    KybCompanySearchResult,
    KybProjectCreate,
    PathStep,
    UboComputation,
    UboControlType,
    UboResultPage,
)
from nexus_contracts.generated.api import (
    Project as ProjectOut,
)
from nexus_contracts.generated.api import UboResult as UboResultOut
from nexus_gateway.authz import authorize
from nexus_gateway.deps import RequestIdJSONResponse, gateway_principal, validate_request_id
from nexus_gateway.middleware import (
    authorize_project,
    call_internal,
    load_project_checked,
    rate_limit,
    write_audit,
)

router = APIRouter(
    tags=["kyb"],
    dependencies=[Depends(validate_request_id), Depends(rate_limit())],
)


UboControlTypeName = Literal[
    "equity_25",
    "voting_proxy",
    "concert_action",
    "agreement_control",
    "senior_management_fallback",
]


def _actor(principal: Principal) -> str:
    return principal.actor or f"user:{principal.user_id or principal.org_id}"


def _project_model(project: Project) -> ProjectOut:
    return ProjectOut.model_validate(
        {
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
    )


def _path(raw: Any) -> list[PathStep]:
    steps: list[PathStep] = []
    for item in raw or []:
        try:
            steps.append(PathStep.model_validate(item))
        except ValueError:
            # Rules may persist the compact {edge_key, rel_type, ratio} form; the API keeps the valid subset.
            continue
    return steps


def _ubo_model(row: UboResult) -> UboResultOut:
    return UboResultOut(
        id=row.id,
        entity_id=row.entity_id,
        person_entity_id=row.person_entity_id,
        person_name=row.person_name,
        ratio=str(row.ratio),
        control_type=UboControlType(root=cast(UboControlTypeName, row.control_type)),
        path=_path(row.path),
        incomplete=bool(row.incomplete),
        missing_note=row.missing_note,
    )


def _load_ubo(
    session: Any,
    project_id: uuid.UUID,
    org_id: uuid.UUID,
    entity_id: uuid.UUID | None,
    rule_run_id: uuid.UUID | None = None,
) -> list[UboResult]:
    clauses: list[Any] = [
        UboResult.project_id == project_id,
        UboResult.org_id == org_id,
        UboResult.is_deleted == 0,
    ]
    if entity_id is not None:
        clauses.append(UboResult.entity_id == entity_id)
    if rule_run_id is not None:
        clauses.append(UboResult.rule_run_id == rule_run_id)
    return list(
        session.execute(
            select(UboResult)
            .where(*clauses)
            .order_by(UboResult.ratio.desc(), UboResult.person_name, UboResult.id)
        )
        .scalars()
        .all()
    )


def _ensure_issuer(session: Any, org_id: uuid.UUID, uscc: str, name: str, actor: str) -> uuid.UUID:
    """Reuse a visible public entity, otherwise create/reuse an org-private subject.

    A caller-provided company name is not a verified public source and must never be
    copied into the shared entity domain. The scoped unique index resolves races.
    """

    def find() -> uuid.UUID | None:
        return session.execute(
            select(Entity.id)
            .where(
                Entity.uscc == uscc,
                Entity.kind == "company",
                Entity.is_deleted == 0,
                or_(Entity.org_id.is_(None), Entity.org_id == org_id),
            )
            .order_by(Entity.org_id.is_(None).desc())
            .limit(1)
        ).scalar_one_or_none()

    existing = find()
    if existing is not None:
        return existing
    inserted = session.execute(
        pg_insert(Entity)
        .values(
            org_id=org_id, kind="company", name=name, uscc=uscc, attrs={}, created_by=actor, updated_by=actor
        )
        .on_conflict_do_nothing()
        .returning(Entity.id)
    ).scalar_one_or_none()
    if inserted is not None:
        return inserted
    existing = find()
    if existing is None:
        raise NexusError("UPSTREAM_UNAVAILABLE", "could not resolve KYB subject")
    return existing


def _repair_project_issuer(principal: Principal, project_id: uuid.UUID) -> uuid.UUID:
    """Repair an older failed KYB project without creating a duplicate project."""
    with session_scope(principal.org_id) as session:
        project = session.execute(
            select(Project).where(Project.id == project_id, Project.is_deleted == 0).with_for_update()
        ).scalar_one_or_none()
        if project is None or project.scenario != "kyb":
            raise NexusError("PROJECT_NOT_FOUND", "project not found")
        if project.issuer_entity_id is None:
            if not project.issuer_key.startswith("kyb:"):
                raise NexusError("VALIDATION_ERROR", "KYB project has no valid subject identifier")
            uscc = project.issuer_key.removeprefix("kyb:")
            project.issuer_entity_id = _ensure_issuer(
                session, principal.org_id, uscc, project.title, _actor(principal)
            )
            project.completeness = "incomplete"
            session.flush()
        return project.issuer_entity_id


def _existing_project(principal: Principal, issuer_key: str) -> uuid.UUID | None:
    with session_scope(principal.org_id) as session:
        return session.execute(
            select(Project.id).where(
                Project.org_id == principal.org_id,
                Project.issuer_key == issuer_key,
                Project.is_deleted == 0,
            )
        ).scalar_one_or_none()


def _project_exists_error(principal: Principal, existing: uuid.UUID) -> NexusError:
    # The uniqueness conflict may concern another group; never disclose its project ID
    # unless the caller can actually read that project.
    try:
        load_project_checked(existing, principal, "read")
    except NexusError as exc:
        if exc.code not in {"PROJECT_NOT_FOUND", "FORBIDDEN"}:
            raise
        return NexusError("PROJECT_EXISTS", "a KYB project for this USCC already exists")
    return NexusError(
        "PROJECT_EXISTS", "a KYB project for this USCC already exists", existing_project_id=str(existing)
    )


@router.post(
    "/kyb/search",
    response_model=KybCompanySearchResult,
    response_class=RequestIdJSONResponse,
    operation_id="searchKybCompanies",
)
def search_kyb_companies(
    body: KybCompanySearchRequest,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> KybCompanySearchResult:
    """Name-first KYB entry point.

    Returns every candidate with the identifiers the user needs to double-check on the official
    registry (USCC on 国家企业信用信息公示系统, LEI at GLEIF, CR at the Hong Kong Companies
    Registry). The first hit is never selected automatically.
    """
    authorize(current, "create", None)
    result = call_internal(
        current,
        "registry",
        "POST",
        "/internal/registry/search",
        payload={"query": body.query, "query_type": "name", "limit": body.limit, "include_local": False},
    )
    return KybCompanySearchResult.model_validate(result)


@router.post(
    "/kyb/projects",
    response_model=ProjectOut,
    status_code=201,
    response_class=RequestIdJSONResponse,
    operation_id="createKybProject",
)
def create_kyb_project(
    body: KybProjectCreate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ProjectOut:
    authorize(current, "create", None)
    if current.user_id is None:
        raise NexusError("UNAUTHORIZED", "user principal required")
    actor = _actor(current)

    with session_scope(current.org_id) as session:
        group = session.get(ProjectGroup, body.group_id)
        if group is None or group.is_deleted != 0 or group.org_id != current.org_id:
            raise NexusError("FORBIDDEN", "project group not found in your organisation")
        if group.code not in current.group_codes:
            raise NexusError("FORBIDDEN", "project group is not one of your groups")

    issuer_key = f"kyb:{body.uscc}"
    existing = _existing_project(current, issuer_key)
    if existing is not None:
        raise _project_exists_error(current, existing)

    title = (body.title or body.company_name or body.uscc)[:200]
    try:
        with session_scope(current.org_id) as session:
            issuer_entity_id = _ensure_issuer(
                session, current.org_id, body.uscc, body.company_name or body.uscc, actor
            )
            project = Project(
                org_id=current.org_id,
                group_id=group.id,
                scenario="kyb",
                exchange=None,
                board=None,
                external_ref=None,
                issuer_key=issuer_key,
                issuer_entity_id=issuer_entity_id,
                title=title,
                completeness="incomplete",
                confidentiality="normal",
                status="created",
                created_by=actor,
                updated_by=actor,
            )
            session.add(project)
            session.flush()
            session.add(
                ProjectMember(
                    org_id=current.org_id,
                    project_id=project.id,
                    user_id=current.user_id,
                    member_role="analyst",
                    created_by=actor,
                    updated_by=actor,
                )
            )
            session.flush()
            project_id = project.id
    except IntegrityError:
        existing = _existing_project(current, issuer_key)
        if existing is None:  # pragma: no cover - unique violation implies a row
            raise
        raise _project_exists_error(current, existing) from None

    write_audit(current, "kyb.project.create", "project", project_id, uscc=body.uscc)
    # Creation is already committed. An ambiguous dispatch failure must not turn
    # it into a failed create request that a user cannot safely retry.
    try:
        load_project_checked(project_id, current, "run")
        accepted = call_internal(current, "agent", "POST", f"/internal/agent/projects/{project_id}/runs")
        if not isinstance(accepted, dict) or str(accepted.get("project_id")) != str(project_id):
            raise NexusError("UPSTREAM_UNAVAILABLE", "agent did not confirm the project run")
    except NexusError as exc:
        logger.warning("KYB project {} could not confirm run dispatch: {}", project_id, exc.code)
        with session_scope(current.org_id) as session:
            pending = session.get(Project, project_id)
            if pending is not None and pending.status == "created":
                pending.status_reason = "任务启动状态未确认，请在项目中查看或重试"
                pending.updated_by = actor

    with session_scope(current.org_id) as session:
        row = session.get(Project, project_id)
        if row is None:  # pragma: no cover - just committed
            raise NexusError("PROJECT_NOT_FOUND", "project not found")
        return _project_model(row)


def _latest_ubo_run(
    session: Any, org_id: uuid.UUID, project_id: uuid.UUID, entity_id: uuid.UUID
) -> RuleRun | None:
    return session.execute(
        select(RuleRun)
        .where(
            RuleRun.org_id == org_id,
            RuleRun.project_id == project_id,
            RuleRun.ubo_entity_id == entity_id,
            RuleRun.ubo_revision.is_not(None),
            RuleRun.is_deleted == 0,
        )
        .order_by(RuleRun.ubo_revision.desc())
        .limit(1)
    ).scalar_one_or_none()


@router.get(
    "/kyb/projects/{project_id}/ubo",
    response_model=UboResultPage,
    response_class=RequestIdJSONResponse,
    operation_id="getUboResults",
)
def get_ubo_results(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
    entity_id: Annotated[uuid.UUID | None, Query()] = None,
) -> UboResultPage:
    project = load_project_checked(project_id, current, "read")
    target = entity_id or project.issuer_entity_id
    with session_scope(current.org_id) as session:
        if target is None:
            return UboResultPage(items=[], incomplete=True, computed_at=None, cycles_truncated=None)
        run = _latest_ubo_run(session, current.org_id, project.id, target)
        # Historical runs without run-level state and failed/running recalculations
        # cannot establish whether an earlier owner projection is still valid.
        pipeline_run = latest_project_run(session, project.id)
        if (
            run is None
            or PENDING_PRIVATE_REVIEW in (getattr(project, "status_reason", None) or "")
            or not ubo_result_is_current(pipeline_run, run)
            or not private_documents_ready(session, project.id)
            or private_evidence_newer(session, project.id, run.created_at)
        ):
            return UboResultPage(items=[], incomplete=True, computed_at=None, cycles_truncated=None)
        rows = _load_ubo(session, project.id, current.org_id, target, run.id)
        return UboResultPage(
            items=[_ubo_model(row) for row in rows],
            incomplete=bool(
                run.ubo_incomplete or run.ubo_cycles_truncated or any(row.incomplete for row in rows)
            ),
            computed_at=run.finished_at,
            cycles_truncated=bool(run.ubo_cycles_truncated),
        )


@router.post(
    "/kyb/projects/{project_id}/ubo",
    response_model=UboComputation,
    response_class=RequestIdJSONResponse,
    operation_id="computeUbo",
)
def compute_ubo(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> UboComputation:
    project = load_project_checked(project_id, current, "read")
    authorize_project(current, "run", project)
    if PENDING_PRIVATE_REVIEW in (project.status_reason or ""):
        raise NexusError("INVALID_PROJECT_STATE", "private evidence requires graph and rule review")
    with session_scope(current.org_id) as session:
        pipeline_run = latest_project_run(session, project.id)
        if pipeline_run is not None and pipeline_run.status == "running":
            raise NexusError("PIPELINE_RUNNING", "project pipeline is running")
        if not private_documents_ready(session, project.id):
            raise NexusError("INVALID_PROJECT_STATE", "私有资料尚未完成处理或需要人工复核")
    issuer_entity_id = _repair_project_issuer(current, project.id)
    result = call_internal(
        current,
        "rules",
        "POST",
        "/internal/rules/ubo",
        payload={"project_id": str(project.id), "persist": True},
    )
    if not isinstance(result, dict):  # pragma: no cover - contract violation upstream
        raise NexusError("UPSTREAM_UNAVAILABLE", "rules returned an invalid UBO result")

    entity_id = result.get("entity_id") or issuer_entity_id
    if entity_id is None:
        raise NexusError("VALIDATION_ERROR", "the project has no issuer entity to traverse")
    with session_scope(current.org_id) as session:
        current_project = session.get(Project, project.id)
        if (
            current_project is None
            or PENDING_PRIVATE_REVIEW in (current_project.status_reason or "")
            or not private_documents_ready(session, project.id)
        ):
            raise NexusError("RULES_RERUNNING", "计算期间私有资料发生变化，请稍后重新核对")
        rows = _load_ubo(session, project.id, current.org_id, uuid.UUID(str(entity_id)))
        owners = [_ubo_model(row) for row in rows]
    write_audit(current, "kyb.ubo.compute", "project", project.id, entity_id=str(entity_id))
    return UboComputation(
        entity_id=uuid.UUID(str(entity_id)),
        owners=owners,
        incomplete=bool(result.get("incomplete") or any(row.incomplete for row in rows)),
        cycles_truncated=bool(result.get("cycles_truncated") or False),
        layers={str(k): int(v) for k, v in (result.get("layers") or {}).items()},
    )


__all__ = ["router"]
