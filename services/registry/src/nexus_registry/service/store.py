"""Persistence for registry lookup: entity view, 30-day cache, validated writes (data-model.md#registry_facts)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema
from sqlalchemy import select
from sqlalchemy.orm import Session

from nexus_common.db import Repository
from nexus_common.models import Entity, RegistryFact
from nexus_registry.service.types import EntityView, FactKind, ProviderName

CACHE_TTL_DAYS = 30
_SCHEMA_PATH = Path(__file__).resolve().parents[5] / "contracts" / "types" / "registry.schema.json"


class _EntityRepository(Repository[Entity]):
    model = Entity


class _RegistryFactRepository(Repository[RegistryFact]):
    model = RegistryFact


def entity_view(entity: Entity) -> EntityView:
    return EntityView(
        id=entity.id,
        org_id=entity.org_id,
        kind=entity.kind,
        name=entity.name,
        uscc=entity.uscc,
        lei=entity.lei,
        attrs=dict(entity.attrs or {}),
    )


def load_entity(session: Session, entity_id: uuid.UUID) -> EntityView | None:
    entity = _EntityRepository(session).get(entity_id)
    return entity_view(entity) if entity is not None else None


class RegistryStore:
    """Reads/writes `registry_facts` inside the caller's RLS-scoped session."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self._repo = _RegistryFactRepository(session)

    def cached(self, entity_id: uuid.UUID, fact_kind: FactKind, now: datetime) -> RegistryFact | None:
        stmt = (
            select(RegistryFact)
            .where(
                RegistryFact.entity_id == entity_id,
                RegistryFact.fact_kind == fact_kind,
                RegistryFact.valid_until > now,
                RegistryFact.is_deleted == 0,
            )
            .order_by(RegistryFact.queried_at.desc(), RegistryFact.created_at.desc())
            .limit(1)
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def cached_many(self, entity_id: uuid.UUID, fact_kind: FactKind, now: datetime) -> list[RegistryFact]:
        latest = self.cached(entity_id, fact_kind, now)
        if latest is None:
            return []
        if fact_kind != "parent" or latest.provider != "gleif":
            return [latest]
        stmt = (
            select(RegistryFact)
            .where(
                RegistryFact.entity_id == entity_id,
                RegistryFact.fact_kind == fact_kind,
                RegistryFact.provider == latest.provider,
                RegistryFact.queried_at == latest.queried_at,
                RegistryFact.valid_until > now,
                RegistryFact.is_deleted == 0,
            )
            .order_by(RegistryFact.created_at, RegistryFact.id)
        )
        return list(self.session.execute(stmt).scalars().all())

    def write(
        self,
        *,
        entity: EntityView,
        provider: ProviderName,
        fact_kind: FactKind,
        payload: dict[str, Any],
        actor: str,
        queried_at: datetime | None = None,
    ) -> RegistryFact:
        validate_payload(fact_kind, payload)
        queried_at = queried_at or datetime.now(UTC)
        return self._repo.add(
            org_id=entity.org_id,
            entity_id=entity.id,
            provider=provider,
            fact_kind=fact_kind,
            payload=payload,
            raw_digest=_digest(payload),
            queried_at=queried_at,
            valid_until=queried_at + timedelta(days=CACHE_TTL_DAYS),
            created_by=actor,
            updated_by=actor,
        )


def validate_payload(fact_kind: FactKind, payload: dict[str, Any]) -> None:
    jsonschema.validate(payload, _fact_schema(fact_kind))


@lru_cache(maxsize=1)
def _registry_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _fact_schema(fact_kind: FactKind) -> dict[str, Any]:
    root = _registry_schema()
    # Validate against a wrapper that keeps $defs visible to the selected fact schema's local #/$defs refs.
    return {
        "$schema": root["$schema"],
        "$ref": f"#/$defs/{fact_kind}",
        "$defs": root["$defs"],
    }


def _digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
