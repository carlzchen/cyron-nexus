"""candidates, candidates/{id}/reviews. Contract: contracts/openapi.yaml.

Confirming a candidate is the four-eyes action that turns a weak ``POSSIBLY_SAME_*`` hint into the
organisation-private ``SAME_*`` evidence used by the next rule run (planning/data-model.md
"确认疑似同一人"): review + entity_link + graph edge commit together, then the gateway calls
``agent rerun-rules`` synchronously and reports the flag delta.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.responses import Response

from nexus_common.auth import Principal
from nexus_common.db import Repository, session_scope
from nexus_common.errors import NexusError
from nexus_common.http import client as http_client
from nexus_common.models import EntityCandidate, EntityLink, GraphEdge, Project, Review
from nexus_contracts.generated.api import (
    Candidate,
    CandidateEvidence,
    CandidatePage,
    CandidateReviewCreate,
    CandidateReviewResult,
    EntityRef,
)
from nexus_gateway import deps
from nexus_gateway.authz import authorize
from nexus_gateway.clients import AgentClient
from nexus_gateway.routers.flags import (
    _assert_not_self_review,
    _ensure_reviewable,
    _entity_refs,
    _new_review_model,
)

router = APIRouter(
    tags=["candidates"],
    dependencies=[Depends(deps.validate_request_id), Depends(deps.rate_limited())],
)

CandidateStatusValue = Literal["pending", "confirmed", "dismissed"]
CandidateDecision = Literal["confirm", "dismiss", "comment"]

PERSON: Final = "possibly_same_person"
COMPANY: Final = "possibly_same_company"
LINK_TYPES: Final[dict[str, tuple[str, str]]] = {
    PERSON: ("same_person", "SAME_PERSON"),
    COMPANY: ("same_company", "SAME_COMPANY"),
}


class _ReviewRepo(Repository[Review]):
    model = Review


class _EntityLinkRepo(Repository[EntityLink]):
    model = EntityLink


class _GraphEdgeRepo(Repository[GraphEdge]):
    model = GraphEdge


def _decimal_str(value: object) -> str:
    text = str(value)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _edge_key(org_id: uuid.UUID, src: uuid.UUID, dst: uuid.UUID, rel_type: str) -> str:
    """sha256(`<org|public>|src|dst|rel_type|discriminator`) (planning/data-model.md#graph_edges)."""
    material = "|".join((str(org_id), str(src), str(dst), rel_type, ""))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _live_links(session: Session, org_id: uuid.UUID, candidate_id: uuid.UUID) -> list[EntityLink]:
    return list(
        session.execute(
            select(EntityLink).where(
                EntityLink.org_id == org_id,
                EntityLink.candidate_id == candidate_id,
                EntityLink.is_deleted == 0,
            )
        )
        .scalars()
        .all()
    )


def _statuses(session: Session, project: Project, candidate_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """confirmed = live entity_link; dismissed = latest review decision; otherwise pending."""
    if not candidate_ids:
        return {}
    confirmed = set(
        session.execute(
            select(EntityLink.candidate_id).where(
                EntityLink.org_id == project.org_id,
                EntityLink.candidate_id.in_(candidate_ids),
                EntityLink.is_deleted == 0,
            )
        )
        .scalars()
        .all()
    )
    latest: dict[uuid.UUID, str] = {}
    rows = session.execute(
        select(Review.target_id, Review.decision)
        .where(Review.target_type == "entity_candidate", Review.target_id.in_(candidate_ids))
        .order_by(Review.created_at, Review.id)
    ).all()
    for candidate_id, decision in rows:
        latest[candidate_id] = decision

    statuses: dict[uuid.UUID, str] = {}
    for candidate_id in candidate_ids:
        if candidate_id in confirmed:
            statuses[candidate_id] = "confirmed"
        elif latest.get(candidate_id) == "dismiss":
            statuses[candidate_id] = "dismissed"
        else:
            statuses[candidate_id] = "pending"
    return statuses


def _evidence(raw: Any) -> list[CandidateEvidence]:
    items: list[CandidateEvidence] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        try:
            items.append(CandidateEvidence.model_validate(item))
        except ValueError:
            continue
    return items


def _candidate_model(
    candidate: EntityCandidate,
    refs: dict[uuid.UUID, EntityRef],
    status: str,
) -> Candidate:
    return Candidate.model_validate(
        {
            "id": candidate.id,
            "kind": candidate.kind,
            "entity_a": refs[candidate.entity_a_id],
            "entity_b": refs[candidate.entity_b_id],
            "confidence": _decimal_str(candidate.confidence),
            "evidence": _evidence(candidate.evidence),
            "status": status,
        }
    )


def _load_candidate_row(session: Session, project: Project, candidate_id: uuid.UUID) -> EntityCandidate:
    """Load a candidate that has at least one end inside the project's subgraph.

    RLS note: ``SELECT ... FOR UPDATE`` is not usable here — a public candidate row (``org_id IS NULL``) is
    not covered by the strict UPDATE policy of an organisation session. Concurrent confirmations are
    serialised by the partial unique index on ``entity_links`` instead (see the route).
    """
    entity_ids = deps._project_entity_ids(session, project)
    candidate = (
        session.execute(
            select(EntityCandidate).where(
                EntityCandidate.id == candidate_id,
                EntityCandidate.is_deleted == 0,
                or_(
                    EntityCandidate.entity_a_id.in_(entity_ids),
                    EntityCandidate.entity_b_id.in_(entity_ids),
                ),
            )
        ).scalar_one_or_none()
        if entity_ids
        else None
    )
    if candidate is None:
        raise NexusError("CANDIDATE_NOT_FOUND", "candidate not found")
    return candidate


def _find_review_edge(
    session: Session, org_id: uuid.UUID, candidate: EntityCandidate, rel_type: str
) -> GraphEdge | None:
    key = _edge_key(org_id, candidate.entity_a_id, candidate.entity_b_id, rel_type)
    return session.execute(
        select(GraphEdge).where(GraphEdge.edge_key == key, GraphEdge.is_deleted == 0)
    ).scalar_one_or_none()


def _write_review_edge(
    session: Session, project: Project, candidate: EntityCandidate, rel_type: str, actor: str
) -> None:
    key = _edge_key(project.org_id, candidate.entity_a_id, candidate.entity_b_id, rel_type)
    _GraphEdgeRepo(session).upsert(
        ["edge_key"],
        {
            "org_id": project.org_id,
            "edge_key": key,
            "src_entity_id": candidate.entity_a_id,
            "dst_entity_id": candidate.entity_b_id,
            "rel_type": rel_type,
            "strength": "strong",
            "props": {"candidate_id": str(candidate.id)},
            "fact_ids": [],
            "provider": "review",
            "created_by": actor,
            "updated_by": actor,
        },
        index_where=GraphEdge.is_deleted == 0,
        update_fields=[
            "src_entity_id",
            "dst_entity_id",
            "rel_type",
            "strength",
            "props",
            "fact_ids",
            "provider",
            "updated_by",
        ],
    )


def _retire_review_edge(
    session: Session, project: Project, candidate: EntityCandidate, rel_type: str
) -> None:
    edge = _find_review_edge(session, project.org_id, candidate, rel_type)
    if edge is not None:
        _GraphEdgeRepo(session).soft_delete(edge.id)


@router.get(
    "/projects/{project_id}/candidates",
    response_model=CandidatePage,
    response_class=deps.RequestIdJSONResponse,
    operation_id="listCandidates",
)
def list_candidates(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(deps.gateway_principal)],
    status: Annotated[CandidateStatusValue | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> CandidatePage:
    project = deps.load_project(project_id, current, "read")

    with session_scope(project.org_id) as session:
        entity_ids = deps._project_entity_ids(session, project)
        rows = (
            session.execute(
                select(EntityCandidate)
                .where(
                    EntityCandidate.is_deleted == 0,
                    or_(
                        EntityCandidate.entity_a_id.in_(entity_ids),
                        EntityCandidate.entity_b_id.in_(entity_ids),
                    ),
                )
                .order_by(
                    EntityCandidate.confidence.desc(),
                    EntityCandidate.created_at.desc(),
                    EntityCandidate.id,
                )
            )
            .scalars()
            .all()
            if entity_ids
            else []
        )
        statuses = _statuses(session, project, [row.id for row in rows])
        refs = _entity_refs(session, {value for row in rows for value in (row.entity_a_id, row.entity_b_id)})
        models = [
            _candidate_model(row, refs, statuses.get(row.id, "pending"))
            for row in rows
            if row.entity_a_id in refs and row.entity_b_id in refs
        ]
        filtered = [model for model in models if status is None or model.status.root == status]
        offset = (page - 1) * size
        items = filtered[offset : offset + size]

    return CandidatePage(items=items, page=page, size=size, total=len(filtered))


@router.post(
    "/projects/{project_id}/candidates/{candidate_id}/reviews",
    response_model=CandidateReviewResult,
    response_class=deps.RequestIdJSONResponse,
    status_code=201,
    operation_id="reviewCandidate",
)
def review_candidate(
    project_id: uuid.UUID,
    candidate_id: uuid.UUID,
    body: CandidateReviewCreate,
    current: Annotated[Principal, Depends(deps.gateway_principal)],
) -> CandidateReviewResult | Response:
    project = deps.load_project(project_id, current, "read")
    decision: CandidateDecision = body.decision

    if decision == "comment":
        authorize(current, "comment", project)
    else:
        authorize(current, "review", project)
        _assert_not_self_review(current, project)
    _ensure_reviewable(project)

    if current.user_id is None:  # pragma: no cover - principal() always resolves a user for JWT auth
        raise NexusError("FORBIDDEN", "missing required role")

    created = 0
    retired = 0
    should_rerun = False
    with session_scope(project.org_id) as session:
        candidate = _load_candidate_row(session, project, candidate_id)
        link_type, rel_type = LINK_TYPES.get(candidate.kind, LINK_TYPES[PERSON])
        live_links = _live_links(session, project.org_id, candidate.id)

        review = _ReviewRepo(session).add(
            org_id=project.org_id,
            project_id=project.id,
            target_type="entity_candidate",
            target_id=candidate.id,
            decision=decision,
            # CandidateReviewCreate has no dismiss_category; the reviews CHECK still requires one for a
            # dismiss row, so store the generic contract value (never exposed as a flag taxonomy).
            dismiss_category="other" if decision == "dismiss" else None,
            reason=body.reason,
            reviewer_id=current.user_id,
            created_by=current.actor or f"user:{current.user_id}",
        )
        actor = current.actor or f"user:{current.user_id}"

        if decision == "confirm":
            # Idempotent retry: an already-confirmed candidate keeps its link/edge, we only re-run the rules.
            if not live_links:
                try:
                    with session.begin_nested():
                        _EntityLinkRepo(session).add(
                            org_id=project.org_id,
                            candidate_id=candidate.id,
                            link_type=link_type,
                            review_id=review.id,
                            created_by=actor,
                            updated_by=actor,
                        )
                except IntegrityError:
                    # A concurrent confirm won the unique index; the link it wrote is equivalent.
                    pass
                _write_review_edge(session, project, candidate, rel_type, actor)
            should_rerun = True
        elif decision == "dismiss":
            for link in live_links:
                _EntityLinkRepo(session).soft_delete(link.id)
            _retire_review_edge(session, project, candidate, rel_type)
            # Removing SAME_* evidence can retire flags, so re-run when a confirmation actually existed.
            should_rerun = bool(live_links)

        review_model = _new_review_model(session, review, current)

    if should_rerun:
        # The decision must be visible to the rule engine, hence the separate, committed transaction.
        agent = AgentClient(current, http_client)
        try:
            try:
                result = agent.rerun_rules(project.id)
            except NexusError as exc:
                if exc.code == "UPSTREAM_UNAVAILABLE":
                    raise NexusError("UPSTREAM_UNAVAILABLE", "决策已保存，请重试以同步核查提示") from exc
                raise
        finally:
            agent.close()
        created = int(result.counts.created)
        retired = int(result.counts.retired)

    return CandidateReviewResult(
        review=review_model,
        flags_created=created,
        flags_retired=retired,
    )


__all__ = ["router"]
