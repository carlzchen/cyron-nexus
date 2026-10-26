"""Case-scoped Q&A (contracts/openapi.yaml tags: qa).

Retrieval and generation are owned by the agent service. The gateway enforces project/session ownership,
rejects questions before parsing finishes, persists the two message rows and returns them in the contract shape.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import select

from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Document, Entity, Project, QaMessage, QaSession
from nexus_contracts.generated.api import (
    EntityKind,
    EntityRef,
    QaAsk,
    QaCitation,
    QaSessionCreate,
    QaSessionPage,
)
from nexus_contracts.generated.api import (
    QaMessage as QaMessageOut,
)
from nexus_contracts.generated.api import QaSession as QaSessionOut
from nexus_gateway.deps import (
    RequestIdJSONResponse,
    gateway_principal,
    load_in_project,
    validate_request_id,
)
from nexus_gateway.middleware import (
    call_internal,
    load_project_checked,
    rate_limit,
    write_audit,
)

router = APIRouter(
    tags=["qa"],
    dependencies=[Depends(validate_request_id), Depends(rate_limit())],
)

_NOT_READY = frozenset({"created", "ingesting", "parsing"})
NO_EVIDENCE_ANSWER = "在本项目资料中未找到依据"


def _actor(principal: Principal) -> str:
    return principal.actor or f"user:{principal.user_id or principal.org_id}"


def _require_user(principal: Principal) -> uuid.UUID:
    if principal.user_id is None:
        raise NexusError("UNAUTHORIZED", "user principal required")
    return principal.user_id


def _session_model(row: QaSession) -> QaSessionOut:
    return QaSessionOut(
        id=row.id,
        project_id=row.project_id,
        flag_id=row.flag_id,
        title=row.title,
        created_at=row.created_at,
    )


def _load_session(session: Any, project: Project, user_id: uuid.UUID, session_id: uuid.UUID) -> QaSession:
    row = session.execute(
        select(QaSession).where(
            QaSession.id == session_id,
            QaSession.project_id == project.id,
            QaSession.org_id == project.org_id,
            QaSession.user_id == user_id,
            QaSession.is_deleted == 0,
        )
    ).scalar_one_or_none()
    if row is None:
        raise NexusError("QA_SESSION_NOT_FOUND", "qa session not found")
    return row


def _citations(session: Any, raw: list[Any]) -> list[QaCitation]:
    result: list[QaCitation] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        document_id = uuid.UUID(str(item["document_id"]))
        document = session.get(Document, document_id)
        page_start = int(item["page_start"])
        result.append(
            QaCitation(
                document_id=document_id,
                document_title=document.title if document is not None else None,
                page_start=page_start,
                page_end=int(item.get("page_end") or page_start),
                quote=str(item.get("quote") or ""),
                chunk_id=uuid.UUID(str(item["chunk_id"])) if item.get("chunk_id") else None,
            )
        )
    return result


def _linked_entities(session: Any, raw_ids: list[Any]) -> list[EntityRef]:
    result: list[EntityRef] = []
    for raw in raw_ids:
        entity = session.get(Entity, uuid.UUID(str(raw)))
        if entity is None or entity.is_deleted != 0:
            continue
        result.append(
            EntityRef(
                id=entity.id,
                kind=EntityKind(root=entity.kind),  # type: ignore[arg-type]
                name=entity.name,
                uscc=entity.uscc,
            )
        )
    return result


def _message_model(row: QaMessage, *, entities: list[EntityRef] | None = None) -> QaMessageOut:
    citations: list[QaCitation] = []
    for item in row.citations or []:
        if not isinstance(item, dict):
            continue
        page_start = int(item.get("page_start") or 1)
        try:
            document_id = uuid.UUID(str(item["document_id"]))
        except (KeyError, ValueError):  # pragma: no cover - malformed row
            continue
        citations.append(
            QaCitation(
                document_id=document_id,
                document_title=item.get("document_title"),
                page_start=page_start,
                page_end=int(item.get("page_end") or page_start),
                quote=str(item.get("quote") or ""),
                chunk_id=uuid.UUID(str(item["chunk_id"])) if item.get("chunk_id") else None,
            )
        )
    if entities is None:
        entities = [
            EntityRef(
                id=uuid.UUID(str(item["id"])),
                kind=EntityKind(root=item.get("kind", "company")),  # type: ignore[arg-type]
                name=str(item.get("name") or ""),
                uscc=item.get("uscc"),
            )
            for item in (row.linked_entities or [])
            if isinstance(item, dict) and item.get("id")
        ]
    return QaMessageOut(
        id=row.id,
        session_id=row.session_id,
        role=row.role,  # type: ignore[arg-type]
        content=row.content,
        rewritten_query=row.rewritten_query,
        linked_entities=entities,
        citations=citations,
        dropped_sentences=int(row.dropped_sentences),
        degraded_level=int(row.degraded_level),
        created_at=row.created_at,
    )


@router.get(
    "/projects/{project_id}/qa/sessions",
    response_model=QaSessionPage,
    response_class=RequestIdJSONResponse,
    operation_id="listQaSessions",
)
def list_qa_sessions(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> QaSessionPage:
    user_id = _require_user(current)
    project = load_project_checked(project_id, current, "read")
    with session_scope(current.org_id) as session:
        rows = list(
            session.execute(
                select(QaSession)
                .where(
                    QaSession.project_id == project.id,
                    QaSession.org_id == current.org_id,
                    QaSession.user_id == user_id,
                    QaSession.is_deleted == 0,
                )
                .order_by(QaSession.updated_at.desc(), QaSession.id)
            )
            .scalars()
            .all()
        )
        items = [_session_model(row) for row in rows]
    return QaSessionPage(items=items, page=1, size=len(items) or 20, total=len(items))


@router.post(
    "/projects/{project_id}/qa/sessions",
    response_model=QaSessionOut,
    status_code=201,
    response_class=RequestIdJSONResponse,
    operation_id="createQaSession",
)
def create_qa_session(
    project_id: uuid.UUID,
    body: QaSessionCreate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> QaSessionOut:
    user_id = _require_user(current)
    project = load_project_checked(project_id, current, "read")
    flag_id: uuid.UUID | None = None
    if body.flag_id is not None:
        flag_id = load_in_project(project, "flag", body.flag_id).id
    actor = _actor(current)

    with session_scope(current.org_id) as session:
        row = QaSession(
            org_id=current.org_id,
            project_id=project.id,
            user_id=user_id,
            flag_id=flag_id,
            title=(body.title or "")[:200],
            created_by=actor,
            updated_by=actor,
        )
        session.add(row)
        session.flush()
        session.refresh(row)
        result = _session_model(row)
    write_audit(current, "qa.session.create", "qa_session", result.id, project_id=str(project.id))
    return result


@router.get(
    "/projects/{project_id}/qa/sessions/{session_id}/messages",
    response_model=list[QaMessageOut],
    response_class=RequestIdJSONResponse,
    operation_id="listQaMessages",
)
def list_qa_messages(
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> list[QaMessageOut]:
    user_id = _require_user(current)
    project = load_project_checked(project_id, current, "read")
    with session_scope(current.org_id) as session:
        _load_session(session, project, user_id, session_id)
        rows = list(
            session.execute(
                select(QaMessage)
                .where(QaMessage.session_id == session_id, QaMessage.org_id == current.org_id)
                .order_by(QaMessage.created_at, QaMessage.id)
            )
            .scalars()
            .all()
        )
        return [_message_model(row) for row in rows]


@router.post(
    "/projects/{project_id}/qa/sessions/{session_id}/messages",
    response_model=list[QaMessageOut],
    response_class=RequestIdJSONResponse,
    operation_id="askQuestion",
)
def ask_question(
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    body: QaAsk,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> list[QaMessageOut]:
    user_id = _require_user(current)
    project = load_project_checked(project_id, current, "read")
    if project.status in _NOT_READY:
        raise NexusError("INVALID_PROJECT_STATE", "the project has not finished parsing")
    with session_scope(current.org_id) as session:
        _load_session(session, project, user_id, session_id)

    result = call_internal(
        current,
        "agent",
        "POST",
        f"/internal/agent/projects/{project.id}/qa",
        payload={
            "session_id": str(session_id),
            "question": body.question,
            "history_limit": 6,
        },
    )
    if not isinstance(result, dict):  # pragma: no cover - contract violation upstream
        raise NexusError("LLM_OUTPUT_INVALID", "agent returned an invalid Q&A result")
    answer = str(result.get("answer") or NO_EVIDENCE_ANSWER)
    actor = _actor(current)

    with session_scope(current.org_id) as session:
        linked = _linked_entities(session, list(result.get("linked_entity_ids") or []))
        citations = _citations(session, list(result.get("citations") or []))
        user_row = QaMessage(
            org_id=current.org_id,
            session_id=session_id,
            role="user",
            content=body.question,
            citations=[],
            linked_entities=[],
            dropped_sentences=0,
            degraded_level=0,
            created_by=actor,
        )
        assistant_row = QaMessage(
            org_id=current.org_id,
            session_id=session_id,
            role="assistant",
            content=answer,
            rewritten_query=str(result.get("rewritten_query") or ""),
            linked_entities=[item.model_dump(mode="json") for item in linked],
            citations=[item.model_dump(mode="json") for item in citations],
            dropped_sentences=int(result.get("dropped_sentences") or 0),
            degraded_level=int(result.get("degraded_level") or 0),
            created_by=actor,
        )
        session.add_all([user_row, assistant_row])
        session.flush()
        session.refresh(user_row)
        session.refresh(assistant_row)
        models = [_message_model(user_row), _message_model(assistant_row, entities=linked)]
    write_audit(current, "qa.ask", "qa_session", session_id, project_id=str(project.id))
    return models


__all__ = ["router"]
