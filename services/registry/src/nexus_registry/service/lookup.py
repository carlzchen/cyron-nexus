"""Registry lookup pipeline: cache → tianyancha_mcp → qcc_mcp → akshare → gleif → document → fixture."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any, cast

import jsonschema
from loguru import logger
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from nexus_common import degrade
from nexus_common.config import get_settings
from nexus_common.db import Repository, session_scope
from nexus_common.errors import NexusError, TransientError
from nexus_common.models import Fact, Project, ProjectDocument, RegistryFact
from nexus_contracts.generated.internal import (
    RegistryFactKind,
    RegistryFactOut,
    RegistryLookupResult,
    RegistryProvider,
    SkippedProvider,
)
from nexus_registry.providers import Provider, build_providers
from nexus_registry.providers.tianyancha import TianyanchaProvider
from nexus_registry.service.store import RegistryStore, load_entity, validate_payload
from nexus_registry.service.types import (
    PROVIDER_ORDER,
    EntityView,
    FactKind,
    ProviderName,
    Skipped,
    SkipReason,
)


class _ProjectRepository(Repository[Project]):
    model = Project


#: Reasons the contract ``SkippedProvider`` enum accepts. Provider-internal reasons (e.g. the
#: Tianyancha entitlement skip ``plan_required``) stay inside the provider and are not serialised.
_CONTRACT_SKIP_REASONS: frozenset[str] = frozenset(
    {
        "disabled",
        "not_applicable",
        "quota_exhausted",
        "circuit_open",
        "rate_limited",
        "error",
        "not_implemented",
        "private_entity",
    }
)


def _default_chain(env: str, org_id: uuid.UUID | None = None) -> list[Provider]:
    """Chain after the cache: Tianyancha first (free registration data), then the M1 layers."""
    return [TianyanchaProvider(org_id=org_id), *build_providers(env=env, org_id=org_id)]


def _provider_sort_key(name: ProviderName) -> int:
    """Contract order, with providers newer than ``PROVIDER_ORDER`` placed first."""
    try:
        return PROVIDER_ORDER.index(name)
    except ValueError:
        return -1


def _drain_skips(provider: Provider) -> list[Skipped]:
    """Skips recorded by an optional ``drain_skipped`` hook (the plain protocol has none)."""
    drain = getattr(provider, "drain_skipped", None)
    if drain is None:
        return []
    return list(drain())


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
    external providers with reason `private_entity` (review S9). When `project_id` is supplied it
    must belong to the caller's org (contracts/internal.yaml), and private entities must belong to
    that project's subgraph; public entities are visible to every org.
    """
    kinds = _unique_kinds(fact_kinds)
    skip_set = frozenset(skip_providers)
    environment = env or get_settings().env
    chain = list(providers) if providers is not None else _default_chain(environment, org_id)

    with session_scope(org_id) as session:
        project: Project | None = None
        if project_id is not None:
            project = _ProjectRepository(session).get(project_id)
            if project is None:
                raise NexusError("PROJECT_NOT_FOUND", "project is not visible to this organisation")
        entity = load_entity(session, entity_id)
        if entity is None:
            raise NexusError("ENTITY_NOT_FOUND", "entity is not visible to this organisation")
        if (
            project is not None
            and entity.org_id is not None
            and not _in_project_subgraph(session, project, entity.id)
        ):
            raise NexusError("ENTITY_NOT_FOUND", "entity does not belong to this project")

    # Public entities must be written in a platform session (RLS: only org_id IS NULL is insertable);
    # private entities are read/written in their owning organisation's session.
    scope_org = entity.org_id
    now = datetime.now(UTC)
    results: list[RegistryFactOut] = []
    skipped: dict[ProviderName, SkipReason] = {}

    with session_scope(scope_org) as session:
        store = RegistryStore(session)
        for kind in kinds:
            cached = [] if force_refresh else store.cached_many(entity.id, kind, now)
            if cached:
                results.extend(_cached_out(row, kind) for row in cached)
                continue

            payloads, provider = _fetch(
                chain, entity, kind, session, skip_set, skipped, environment, project_id
            )
            if not payloads or provider is None:
                continue
            try:
                # Validate the whole response before writing any of its rows.
                for payload in payloads:
                    validate_payload(kind, payload)
                queried_at = datetime.now(UTC)
                for payload in payloads:
                    row = store.write(
                        entity=entity,
                        provider=provider,
                        fact_kind=kind,
                        payload=payload,
                        actor=actor,
                        queried_at=queried_at,
                    )
                    results.append(_fresh_out(row.id, provider, kind, payload, row.queried_at))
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

    return RegistryLookupResult(
        entity_id=entity.id,
        results=results,
        skipped=[
            SkippedProvider(
                provider=RegistryProvider.model_validate(name),
                reason=reason,
            )
            for name, reason in sorted(skipped.items(), key=lambda item: _provider_sort_key(item[0]))
        ],
        degraded_level=degrade.noted_level(),
    )


def _in_project_subgraph(session: Session, project: Project, entity_id: uuid.UUID) -> bool:
    """A private entity is in a project only if it is the issuer or linked by one of its facts."""
    if project.issuer_entity_id == entity_id:
        return True
    document_ids = select(ProjectDocument.document_id).where(
        ProjectDocument.project_id == project.id,
        ProjectDocument.is_deleted == 0,
    )
    exists = (
        select(Fact.id)
        .where(
            Fact.document_id.in_(document_ids),
            Fact.is_deleted == 0,
            or_(Fact.subject_entity_id == entity_id, Fact.object_entity_id == entity_id),
        )
        .limit(1)
    )
    return session.scalar(exists) is not None


def _fetch(
    chain: Sequence[Provider],
    entity: EntityView,
    kind: FactKind,
    session: Session,
    skip_set: frozenset[str],
    skipped: dict[ProviderName, SkipReason],
    env: str,
    project_id: uuid.UUID | None,
) -> tuple[list[dict[str, Any]], ProviderName | None]:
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
            fetch_many = getattr(provider, "fetch_many", None)
            if fetch_many is None:
                payload = provider.fetch(entity=entity, fact_kind=kind, session=session)
                payloads = [payload] if payload else []
            else:
                payloads = fetch_many(entity=entity, fact_kind=kind, session=session)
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
        provider_skips = _drain_skips(provider)
        if payloads:
            return payloads, name
        # A provider that skipped without raising (quota exhausted, …) still tells the caller
        # why; the chain then moves on to the next layer. Provider-internal reasons that the
        # contract does not define (e.g. Tianyancha's ``plan_required``) stay inside the provider.
        for skip in provider_skips:
            if skip.reason in _CONTRACT_SKIP_REASONS:
                skipped.setdefault(name, skip.reason)
    return [], None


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
