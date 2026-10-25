"""flags, flags/{id}, flags/{id}/reviews, rule-runs/latest. Contract: contracts/openapi.yaml.

Reads stay in the gateway (read-only ``session_scope`` queries); the only write here is the append-only
``reviews`` row plus the matching ``flags.review_status`` transition, which planning/data-model.md#
"并发与一致性" puts in one transaction with ``SELECT ... FOR UPDATE`` on the flag.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Final, Literal

import yaml
from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, select
from sqlalchemy.orm import Session
from starlette.responses import Response

from nexus_common.auth import Principal
from nexus_common.db import Repository, session_scope
from nexus_common.errors import NexusError
from nexus_common.models import (
    Document,
    Entity,
    Fact,
    Flag,
    Project,
    ProjectDocument,
    Review,
    RuleRun,
    RuleSet,
    User,
)
from nexus_contracts.generated.api import (
    EntityRef,
    EvidenceItem,
    FlagDetail,
    FlagPage,
    FlagReviewCreate,
    PathStep,
    Quote,
    RuleCoverage,
    RuleRunSummary,
    UserRef,
)
from nexus_contracts.generated.api import (
    Flag as FlagModel,
)
from nexus_contracts.generated.api import (
    Review as ReviewModel,
)
from nexus_gateway import deps
from nexus_gateway.authz import authorize

router = APIRouter(
    tags=["flags"],
    dependencies=[Depends(deps.validate_request_id), Depends(deps.rate_limited())],
)

SeverityValue = Literal["high", "medium", "low", "info"]
ReviewStatusValue = Literal["open", "confirmed", "dismissed"]
OutcomeValue = Literal["hit", "data_insufficient"]
DecisionValue = Literal["confirm", "dismiss", "comment", "acknowledge"]
RuleRule = dict[str, Any]

_STATUS_TO_REVIEW_STATUS: Final[dict[str, str]] = {
    "confirm": "confirmed",
    "acknowledge": "confirmed",
    "dismiss": "dismissed",
}


class _ReviewRepo(Repository[Review]):
    model = Review


# --------------------------------------------------------------------------- errors / shared review rules


def _forbidden(detail: str = "missing required role") -> NexusError:
    return NexusError("FORBIDDEN", detail)


def _assert_not_self_review(principal: Principal, project: Project) -> None:
    """Four-eyes rule (openapi info description): the reviewer may not be the creator or an analyst member."""
    if principal.user_id is None:
        raise _forbidden()
    if _is_project_creator(principal, project) or _is_analyst_member(principal, project):
        raise NexusError(
            "SELF_REVIEW_FORBIDDEN",
            "project creator or analyst member cannot review their own project",
        )


def _is_project_creator(principal: Principal, project: Project) -> bool:
    if principal.user_id is not None and project.created_by == f"user:{principal.user_id}":
        return True
    return bool(principal.actor) and project.created_by == principal.actor


def _is_analyst_member(principal: Principal, project: Project) -> bool:
    for member in project.project_members or []:
        if getattr(member, "is_deleted", 0):
            continue
        if member.user_id == principal.user_id and member.member_role == "analyst":
            return True
    return False


def _ensure_reviewable(project: Project) -> None:
    """Flag/candidate reviews only happen while the project is paused for review."""
    if project.status == "ruling":
        # reviewing -> ruling -> reviewing is the "confirmed a candidate, rules are running again" window.
        raise NexusError("RULES_RERUNNING", "rules are being re-run for this project")
    if project.status != "reviewing":
        raise NexusError(
            "INVALID_PROJECT_STATE",
            f"project status is {project.status}, reviews require reviewing",
        )


def _validate_flag_decision(decision: str, category: str | None, flag: Flag) -> None:
    if decision == "dismiss":
        if not category:
            raise NexusError("VALIDATION_ERROR", "dismiss requires dismiss_category")
    elif category:
        raise NexusError("VALIDATION_ERROR", "dismiss_category is only allowed with dismiss")

    if decision == "acknowledge" and flag.outcome != "data_insufficient":
        raise NexusError("VALIDATION_ERROR", "acknowledge is only for data_insufficient flags")
    if flag.outcome == "data_insufficient" and decision in {"confirm", "dismiss"}:
        raise NexusError("VALIDATION_ERROR", "data_insufficient flags must be acknowledged")


# --------------------------------------------------------------------------- read helpers


def _entity_refs(session: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, EntityRef]:
    if not ids:
        return {}
    rows = session.execute(select(Entity).where(Entity.id.in_(ids))).scalars().all()
    return {
        row.id: EntityRef.model_validate({"id": row.id, "kind": row.kind, "name": row.name, "uscc": row.uscc})
        for row in rows
    }


def _latest_succeeded_run_id(session: Session, project_id: uuid.UUID) -> uuid.UUID | None:
    return session.execute(
        select(RuleRun.id)
        .where(
            RuleRun.project_id == project_id,
            RuleRun.status == "succeeded",
            RuleRun.is_deleted == 0,
        )
        .order_by(RuleRun.started_at.desc(), RuleRun.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()


def _rule_definitions(
    session: Session, rule_run_id: uuid.UUID, cache: dict[uuid.UUID, dict[str, RuleRule]]
) -> dict[str, RuleRule]:
    if rule_run_id in cache:
        return cache[rule_run_id]
    rules: dict[str, RuleRule] = {}
    run = session.get(RuleRun, rule_run_id)
    rule_set = session.get(RuleSet, run.rule_set_id) if run is not None else None
    if rule_set is not None:
        try:
            definition = yaml.safe_load(rule_set.definition) or {}
        except yaml.YAMLError:
            definition = {}
        for item in definition.get("rules", []) if isinstance(definition, dict) else []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                rules[item["id"]] = item
    cache[rule_run_id] = rules
    return rules


def _path_steps(flag: Flag) -> list[PathStep]:
    steps: list[PathStep] = []
    for raw in flag.path or []:
        if isinstance(raw, dict):
            steps.append(PathStep.model_validate(raw))
    return steps


def _flag_model(
    session: Session,
    flag: Flag,
    *,
    latest_run_id: uuid.UUID | None,
    rules: dict[str, RuleRule],
    refs: dict[uuid.UUID, EntityRef],
) -> FlagModel:
    rule = rules.get(flag.rule_id, {})
    steps = _path_steps(flag)
    return FlagModel.model_validate(
        {
            "id": flag.id,
            "rule_id": flag.rule_id,
            "rule_version": flag.rule_version,
            "title": str(rule.get("title") or flag.rule_id),
            "severity": flag.severity,
            "outcome": flag.outcome,
            "subject": refs.get(flag.subject_entity_id) if flag.subject_entity_id else None,
            "object": refs.get(flag.object_entity_id) if flag.object_entity_id else None,
            "review_status": flag.review_status,
            "sac_refs": list(flag.sac_refs or []),
            "degraded_level": flag.degraded_level,
            # A re-run that no longer hits an already-reviewed flag leaves rule_run_id on the run that found
            # it (planning/data-model.md#flags, services/rules/README.md#输出).
            "still_hit": latest_run_id is not None and flag.rule_run_id == latest_run_id,
            "missing_requirements": list(flag.missing_requirements or []),
            # M1 stores the shortest path only, so the number of known paths is 0 or 1.
            "paths_count": 1 if steps else 0,
            "created_at": flag.created_at,
            "updated_at": flag.updated_at,
        }
    )


def _explanation(flag: Flag, rule: RuleRule, model: FlagModel, path_len: int) -> str:
    if flag.outcome == "data_insufficient":
        missing = "、".join(model.missing_requirements) or "数据"
        return f"数据不足，无法判定：缺少 {missing}"
    template = rule.get("explanation")
    if not isinstance(template, str) or not template:
        return str(rule.get("title") or flag.rule_id)
    values = {
        "object": model.object.name if model.object is not None else "",
        "subject": model.subject.name if model.subject is not None else "",
        "hops": str(path_len),
        # The rule engine's rendered detail is not persisted on the flag row; the path itself is.
        "detail": "",
    }
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError):
        return template


def _evidence_items(session: Session, project: Project, flag: Flag) -> list[EvidenceItem]:
    """Evidence quotes come only from documents of *this* project.

    A flag row can outlive a document's membership of the project (or carry a stale/foreign fact id), so the
    fact → document join goes through ``project_documents``. Evidence of a fact that is not part of this
    project is dropped instead of exposing another project's private text.
    """
    raw_items = [item for item in (flag.evidence or []) if isinstance(item, dict)]
    fact_ids = {
        item["fact_id"] for item in raw_items if isinstance(item.get("fact_id"), str) and item["fact_id"]
    }
    facts: dict[str, Fact] = {}
    titles: dict[uuid.UUID, str] = {}
    if fact_ids:
        rows = session.execute(
            select(Fact)
            .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
            .where(
                Fact.id.in_({uuid.UUID(f) for f in fact_ids}),
                Fact.is_deleted == 0,
                ProjectDocument.project_id == project.id,
                ProjectDocument.is_deleted == 0,
            )
        ).scalars()
        for fact in rows:
            facts[str(fact.id)] = fact
        doc_ids = {fact.document_id for fact in facts.values()}
        titles = {
            row.id: row.title
            for row in session.execute(
                select(Document)
                .join(ProjectDocument, ProjectDocument.document_id == Document.id)
                .where(
                    Document.id.in_(doc_ids),
                    Document.is_deleted == 0,
                    ProjectDocument.project_id == project.id,
                    ProjectDocument.is_deleted == 0,
                )
            ).scalars()
        }

    allowed = {"kind", "fact_id", "txn_id", "quote", "provider", "queried_at", "note"}
    items: list[EvidenceItem] = []
    for raw in raw_items:
        payload = {key: value for key, value in raw.items() if key in allowed and value is not None}
        payload.setdefault("kind", "bank_txn" if raw.get("txn_id") else "fact")
        fact_id = raw.get("fact_id")
        if isinstance(fact_id, str) and fact_id:
            if fact_id not in facts:
                # Not a fact of this project (or already gone): never leak its quote.
                continue
            fact = facts[fact_id]
            if "quote" not in payload:
                payload["quote"] = Quote.model_validate(
                    {
                        "document_id": fact.document_id,
                        "document_title": titles.get(fact.document_id),
                        "page_start": fact.page_start,
                        "page_end": fact.page_end,
                        "text": fact.quote,
                    }
                )
        try:
            items.append(EvidenceItem.model_validate(payload))
        except ValueError:
            continue
    return items


def _review_models(
    session: Session, reviews: list[Review], names: dict[uuid.UUID, str] | None = None
) -> list[ReviewModel]:
    if not reviews:
        return []
    if names is None:
        reviewer_ids = {review.reviewer_id for review in reviews}
        names = {
            row.id: row.display_name
            for row in session.execute(select(User).where(User.id.in_(reviewer_ids))).scalars()
        }
    return [
        ReviewModel.model_validate(
            {
                "id": review.id,
                "target_type": review.target_type,
                "target_id": review.target_id,
                "decision": review.decision,
                "dismiss_category": review.dismiss_category,
                "reason": review.reason,
                "reviewer": UserRef(
                    user_id=review.reviewer_id,
                    display_name=names.get(review.reviewer_id, str(review.reviewer_id)),
                ),
                "created_at": review.created_at,
            }
        )
        for review in reviews
    ]


def _new_review_model(session: Session, review: Review, principal: Principal) -> ReviewModel:
    name = principal.actor.removeprefix("user:") or str(review.reviewer_id)
    if principal.user_id is not None:
        user = session.get(User, principal.user_id)
        if user is not None:
            name = user.display_name
    return _review_models(session, [review], {review.reviewer_id: name})[0]


# --------------------------------------------------------------------------- routes


@router.get(
    "/projects/{project_id}/flags",
    response_model=FlagPage,
    response_class=deps.RequestIdJSONResponse,
    operation_id="listFlags",
)
def list_flags(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(deps.gateway_principal)],
    severity: Annotated[SeverityValue | None, Query()] = None,
    review_status: Annotated[ReviewStatusValue | None, Query()] = None,
    outcome: Annotated[OutcomeValue | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> FlagPage:
    project = deps.load_project(project_id, current, "read")

    with session_scope(project.org_id) as session:
        stmt = select(Flag).where(Flag.project_id == project.id, Flag.is_deleted == 0)
        if severity is not None:
            stmt = stmt.where(Flag.severity == severity)
        if review_status is not None:
            stmt = stmt.where(Flag.review_status == review_status)
        if outcome is not None:
            stmt = stmt.where(Flag.outcome == outcome)

        total = len(session.execute(stmt.with_only_columns(Flag.id)).all())
        rows = (
            session.execute(
                stmt.order_by(
                    case(
                        (Flag.severity == "high", 0),
                        (Flag.severity == "medium", 1),
                        (Flag.severity == "low", 2),
                        else_=3,
                    ),
                    Flag.created_at.desc(),
                    Flag.id,
                )
                .offset((page - 1) * size)
                .limit(size)
            )
            .scalars()
            .all()
        )

        latest_run_id = _latest_succeeded_run_id(session, project.id)
        cache: dict[uuid.UUID, dict[str, RuleRule]] = {}
        refs = _entity_refs(
            session,
            {value for flag in rows for value in (flag.subject_entity_id, flag.object_entity_id) if value},
        )
        items = [
            _flag_model(
                session,
                flag,
                latest_run_id=latest_run_id,
                rules=_rule_definitions(session, flag.rule_run_id, cache),
                refs=refs,
            )
            for flag in rows
        ]

    return FlagPage(items=items, page=page, size=size, total=total)


@router.get(
    "/projects/{project_id}/flags/{flag_id}",
    response_model=FlagDetail,
    response_class=deps.RequestIdJSONResponse,
    operation_id="getFlag",
)
def get_flag(
    project_id: uuid.UUID,
    flag_id: uuid.UUID,
    current: Annotated[Principal, Depends(deps.gateway_principal)],
) -> FlagDetail:
    project = deps.load_project(project_id, current, "read")
    flag = deps.load_in_project(project, "flag", flag_id)

    with session_scope(project.org_id) as session:
        latest_run_id = _latest_succeeded_run_id(session, project.id)
        cache: dict[uuid.UUID, dict[str, RuleRule]] = {}
        rules = _rule_definitions(session, flag.rule_run_id, cache)
        refs = _entity_refs(
            session,
            {value for value in (flag.subject_entity_id, flag.object_entity_id) if value},
        )
        model = _flag_model(session, flag, latest_run_id=latest_run_id, rules=rules, refs=refs)
        steps = _path_steps(flag)
        reviews = (
            session.execute(
                select(Review)
                .where(Review.target_type == "flag", Review.target_id == flag.id)
                .order_by(Review.created_at, Review.id)
            )
            .scalars()
            .all()
        )
        return FlagDetail.model_validate(
            {
                **model.model_dump(),
                "explanation": _explanation(flag, rules.get(flag.rule_id, {}), model, len(steps)),
                "path": steps,
                "alt_paths": [],
                "evidence": _evidence_items(session, project, flag),
                "reviews": _review_models(session, list(reviews)),
            }
        )


@router.post(
    "/projects/{project_id}/flags/{flag_id}/reviews",
    response_model=ReviewModel,
    response_class=deps.RequestIdJSONResponse,
    status_code=201,
    operation_id="reviewFlag",
)
def review_flag(
    project_id: uuid.UUID,
    flag_id: uuid.UUID,
    body: FlagReviewCreate,
    current: Annotated[Principal, Depends(deps.gateway_principal)],
) -> ReviewModel | Response:
    project = deps.load_project(project_id, current, "read")
    decision: DecisionValue = body.decision.root
    category = body.dismiss_category.root if body.dismiss_category is not None else None

    if decision == "comment":
        authorize(current, "comment", project)
    else:
        # Role check runs before the project-state / four-eyes checks so an analyst gets 403, not 409.
        authorize(current, "review", project)
        _assert_not_self_review(current, project)
    _ensure_reviewable(project)

    if current.user_id is None:  # pragma: no cover - principal() always resolves a user for JWT auth
        raise _forbidden()

    with session_scope(project.org_id) as session:
        flag = _lock_flag_row(session, project, flag_id)
        _validate_flag_decision(decision, category, flag)
        review = _ReviewRepo(session).add(
            org_id=project.org_id,
            project_id=project.id,
            target_type="flag",
            target_id=flag.id,
            decision=decision,
            dismiss_category=category,
            reason=body.reason,
            reviewer_id=current.user_id,
            created_by=current.actor or f"user:{current.user_id}",
        )
        new_status = _STATUS_TO_REVIEW_STATUS.get(decision)
        if new_status is not None:
            flag.review_status = new_status
            flag.updated_by = current.actor or f"user:{current.user_id}"
            session.flush()
        return _new_review_model(session, review, current)


def _lock_flag_row(session: Session, project: Project, flag_id: uuid.UUID) -> Flag:
    """Prove project membership with the canonical loader, then lock the row for the review transaction."""
    deps.load_in_project(project, "flag", flag_id)
    flag = session.execute(
        select(Flag)
        .where(Flag.id == flag_id, Flag.project_id == project.id, Flag.is_deleted == 0)
        .with_for_update()
    ).scalar_one_or_none()
    if flag is None:  # pragma: no cover - soft-deleted between the two reads
        raise NexusError("FLAG_NOT_FOUND", "flag not found")
    return flag


@router.get(
    "/projects/{project_id}/rule-runs/latest",
    response_model=RuleRunSummary,
    response_class=deps.RequestIdJSONResponse,
    operation_id="getLatestRuleRun",
)
def get_latest_rule_run(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(deps.gateway_principal)],
) -> RuleRunSummary:
    project = deps.load_project(project_id, current, "read")
    with session_scope(project.org_id) as session:
        run = session.execute(
            select(RuleRun)
            .where(RuleRun.project_id == project.id, RuleRun.is_deleted == 0)
            .order_by(RuleRun.started_at.desc(), RuleRun.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if run is None:
            raise NexusError("RULE_RUN_NOT_FOUND", "this project has no rule run yet")
        rule_set = session.get(RuleSet, run.rule_set_id)
        coverage = [RuleCoverage.model_validate(item) for item in (run.coverage or [])]
        return RuleRunSummary.model_validate(
            {
                "rule_run_id": run.id,
                "rule_set_code": rule_set.code if rule_set is not None else "",
                "rule_set_version": rule_set.version if rule_set is not None else "",
                "status": run.status,
                "backend": run.graph_backend,
                "degraded_level": run.degraded_level,
                "started_at": run.started_at,
                "finished_at": run.finished_at,
                "coverage": coverage,
            }
        )


__all__ = ["router"]
