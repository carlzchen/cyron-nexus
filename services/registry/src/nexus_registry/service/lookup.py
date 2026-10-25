"""Registry lookup pipeline: cache → qcc_mcp → akshare → gleif → document → fixture (spec 10.2)."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any, cast

import jsonschema
from loguru import logger
from sqlalchemy.orm import Session

from nexus_common import degrade
from nexus_common.config import get_settings
from nexus_common.db import session_scope
from nexus_common.errors import NexusError, TransientError
from nexus_common.models import RegistryFact
from nexus_contracts.generated.internal import (
    RegistryFactKind,
    RegistryFactOut,
    RegistryLookupResult,
    RegistryProvider,
    SkippedProvider,
)
from nexus_registry.providers import Provider, build_providers
from nexus_registry.service.store import RegistryStore, load_entity
from nexus_registry.service.types import (
    PROVIDER_ORDER,
    EntityView,
    FactKind,
    ProviderName,
    SkipReason,
)


def lookup(
    *,
    entity_id: uuid.UUID,
    fact_kinds: Sequence[str],
    org_id: uuid.UUID,
    actor: str,
    project_id: uuid.UUID | None = None,
    skip_providers: Sequence[str] = (),
    force_refresh: bool = False,
    providers: Sequence[Provider] | None = None,
    env: str | None = None,
) -> RegistryLookupResult:
    """Run the data chain for every requested fact kind, stopping at the first layer with data.

    A valid cache row (30 days) short-circuits the chain for that kind; a private entity skips the
    external providers with reason `private_entity` (review S9). `project_id` is metering metadata.
    """
    kinds = _unique_kinds(fact_kinds)
    skip_set = frozenset(skip_providers)
    environment = env or get_settings().env
    chain = list(providers) if providers is not None else build_providers(env=environment)

    with session_scope(org_id) as session:
        entity = load_entity(session, entity_id)
    if entity is None:
        raise NexusError("ENTITY_NOT_FOUND", "entity is not visible to this organisation")

    # Public entities must be written in a platform session (RLS: only org_id IS NULL is insertable);
    # private entities are read/written in their owning organisation's session.
    scope_org = entity.org_id
    now = datetime.now(UTC)
    results: list[RegistryFactOut] = []
    skipped: dict[ProviderName, SkipReason] = {}

    with session_scope(scope_org) as session:
        store = RegistryStore(session)
        for kind in kinds:
            cached = None if force_refresh else store.cached(entity.id, kind, now)
            if cached is not None:
                results.append(_cached_out(cached, kind))
                continue

            payload, provider = _fetch(
                chain, entity, kind, session, skip_set, skipped, environment, project_id
            )
            if payload is None or provider is None:
                continue
            try:
                row = store.write(
                    entity=entity,
                    provider=provider,
                    fact_kind=kind,
                    payload=payload,
                    actor=actor,
                )
            except jsonschema.ValidationError as exc:
                logger.warning(
                    "registry: {provider} returned an invalid {kind} payload for {entity}: {error}",
                    provider=provider,
                    kind=kind,
                    entity=str(entity.id),
                    error=exc.message,
                )
                skipped.setdefault(provider, "error")
                continue
            results.append(_fresh_out(row.id, provider, kind, payload, row.queried_at))

    return RegistryLookupResult(
        entity_id=entity.id,
        results=results,
        skipped=[
            SkippedProvider(
                provider=RegistryProvider.model_validate(name),
                reason=reason,
            )
            for name, reason in sorted(skipped.items(), key=lambda item: PROVIDER_ORDER.index(item[0]))
        ],
        degraded_level=degrade.noted_level(),
    )


def _fetch(
    chain: Sequence[Provider],
    entity: EntityView,
    kind: FactKind,
    session: Session,
    skip_set: frozenset[str],
    skipped: dict[ProviderName, SkipReason],
    env: str,
    project_id: uuid.UUID | None,
) -> tuple[dict[str, Any] | None, ProviderName | None]:
    for provider in chain:
        name: ProviderName = provider.name
        if name in skip_set:
            skipped.setdefault(name, "disabled")
            continue
        reason = provider.skip_reason(private_entity=entity.is_private, env=env)
        if reason is not None:
            skipped.setdefault(name, reason)
            continue
        try:
            payload = provider.fetch(entity=entity, fact_kind=kind, session=session)
        except TransientError as exc:
            logger.warning(
                "registry: provider {provider} failed for {kind} (project {project}): {error}",
                provider=name,
                kind=kind,
                project=str(project_id) if project_id else "-",
                error=str(exc),
            )
            skipped.setdefault(name, "error")
            degrade.note(2, f"registry:{name}")
            continue
        if payload:
            return payload, name
    return None, None


def _unique_kinds(fact_kinds: Iterable[str]) -> list[FactKind]:
    allowed = {"basic", "shareholder", "officer", "investment", "ubo", "parent", "change_record"}
    seen: set[str] = set()
    kinds: list[FactKind] = []
    for raw in fact_kinds:
        kind = str(raw)
        if kind not in allowed:
            raise NexusError("VALIDATION_ERROR", f"unknown registry fact kind: {kind}")
        if kind not in seen:
            seen.add(kind)
            kinds.append(cast(FactKind, kind))
    return kinds


def _cached_out(row: RegistryFact, kind: FactKind) -> RegistryFactOut:
    return RegistryFactOut(
        id=row.id,
        provider=RegistryProvider.model_validate(row.provider),
        fact_kind=RegistryFactKind.model_validate(kind),
        payload=dict(row.payload or {}),
        queried_at=row.queried_at,
        from_cache=True,
    )


def _fresh_out(
    row_id: uuid.UUID,
    provider: ProviderName,
    kind: FactKind,
    payload: dict[str, Any],
    queried_at: datetime,
) -> RegistryFactOut:
    return RegistryFactOut(
        id=row_id,
        provider=RegistryProvider.model_validate(provider),
        fact_kind=RegistryFactKind.model_validate(kind),
        payload=dict(payload),
        queried_at=queried_at,
        from_cache=False,
    )
