"""POST /internal/registry/search. Contract: contracts/internal.yaml.

Locate candidate companies on the data chain (cache -> qcc -> akshare -> gleif). The
endpoint never picks the first hit: callers must show every candidate and let the user
choose (UC-2).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import or_, select

from nexus_common.auth import Principal, internal_principal
from nexus_common.db import session_scope
from nexus_common.errors import TransientError
from nexus_common.models import Entity
from nexus_contracts.generated.internal import (
    RegistryProvider,
    RegistrySearchHit,
    RegistrySearchRequest,
    RegistrySearchResult,
    SkippedProvider,
)
from nexus_registry.providers.akshare import AkshareProvider
from nexus_registry.providers.gleif import GLEIF_API_BASE, GLEIF_HEADERS, GleifProvider
from nexus_registry.providers.qcc import QccProvider
from nexus_registry.providers.tianyancha import TianyanchaProvider

router = APIRouter(tags=["registry"])


def get_qcc_provider() -> QccProvider:
    return QccProvider()


def get_tianyancha_provider() -> TianyanchaProvider:
    return TianyanchaProvider()


def get_akshare_provider() -> AkshareProvider:
    return AkshareProvider()


def get_gleif_provider() -> GleifProvider:
    return GleifProvider()


@router.post(
    "/internal/registry/search",
    response_model=RegistrySearchResult,
    operation_id="registrySearchEntity",
)
def registry_search(
    body: RegistrySearchRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
    qcc: Annotated[QccProvider, Depends(get_qcc_provider)],
    tianyancha: Annotated[TianyanchaProvider, Depends(get_tianyancha_provider)],
    akshare: Annotated[AkshareProvider, Depends(get_akshare_provider)],
    gleif: Annotated[GleifProvider, Depends(get_gleif_provider)],
) -> RegistrySearchResult:
    query_type = body.query_type or "name"
    limit = body.limit or 10
    hits: list[RegistrySearchHit] = []
    skipped: list[SkippedProvider] = []

    # 1. Local cache: entities already known to the platform (public + caller's org). Callers that
    # need a registry identifier (KYB project creation) pass include_local=false, because documents
    # mention entities without any USCC/LEI/CR and a cache hit must not hide the registry chain.
    if body.include_local is not False:
        hits.extend(_local_hits(principal.org_id, body.query, query_type, limit))
        if hits:
            return RegistrySearchResult(hits=hits[:limit], skipped=skipped)

    # 2. Paid QCC MCP.
    qcc_result = qcc.search(body.query, query_type=query_type, limit=limit, org_id=principal.org_id)
    skipped.extend(_skips(qcc_result.skipped))
    if qcc_result:
        hits.extend(
            RegistrySearchHit(
                entity_id=None,
                name=item.name,
                uscc=item.uscc,
                lei=item.lei,
                hk_cr_no=body.query if query_type == "hk_cr_no" else None,
                provider=RegistryProvider.model_validate("qcc_mcp"),
                confidence=item.confidence,
                registered_address=item.registered_address,
                status_text=item.status_text,
            )
            for item in qcc_result
        )
        return RegistrySearchResult(hits=hits[:limit], skipped=skipped)

    # 3. Tianyancha MCP (name or USCC; the free plan covers basic registration data).
    if query_type in ("name", "uscc"):
        ty_result = tianyancha.search(
            body.query, query_type=query_type, limit=limit, org_id=principal.org_id
        )
        skipped.extend(_skips(ty_result.skipped))
        if ty_result:
            hits.extend(
                RegistrySearchHit(
                    entity_id=None,
                    name=item.name,
                    uscc=item.uscc,
                    lei=None,
                    hk_cr_no=body.query if query_type == "hk_cr_no" else None,
                    provider=RegistryProvider.model_validate("tianyancha_mcp"),
                    confidence=item.confidence,
                    registered_address=None,
                    status_text=item.status_text,
                )
                for item in ty_result
            )
            return RegistrySearchResult(hits=hits[:limit], skipped=skipped)

    # 4. AKShare (listed A shares only; 6-digit codes).
    if query_type in ("name", "uscc"):
        akshare_result = akshare.search(body.query, limit=limit)
        skipped.extend(_skips(akshare_result.skipped))
        if akshare_result:
            hits.extend(
                RegistrySearchHit(
                    entity_id=None,
                    name=item.name,
                    uscc=item.uscc,
                    lei=None,
                    hk_cr_no=None,
                    provider=RegistryProvider.model_validate("akshare"),
                    confidence=item.confidence,
                    registered_address=item.registered_address,
                    status_text=item.status_text,
                )
                for item in akshare_result
            )
            return RegistrySearchResult(hits=hits[:limit], skipped=skipped)

    # 5. GLEIF (free; name/fulltext or direct LEI).
    if query_type in ("name", "lei"):
        try:
            gleif_hits = _gleif_hits(gleif, body.query, query_type, limit)
        except TransientError:
            skipped.append(_skip("gleif", "error"))
        else:
            hits.extend(gleif_hits)
            if not gleif_hits and not hits:
                skipped.append(_skip("gleif", "not_applicable"))

    return RegistrySearchResult(hits=hits[:limit], skipped=skipped)


def _local_hits(org_id: uuid.UUID, query: str, query_type: str, limit: int) -> list[RegistrySearchHit]:
    with session_scope(org_id) as session:
        stmt = select(Entity).where(Entity.is_deleted == 0)
        if query_type == "uscc":
            stmt = stmt.where(Entity.uscc == query)
        elif query_type == "lei":
            stmt = stmt.where(Entity.lei == query.strip().upper())
        elif query_type == "hk_cr_no":
            stmt = stmt.where(Entity.hk_cr_no == query)
        else:
            stmt = stmt.where(or_(Entity.name == query, Entity.name.ilike(f"%{query}%")))
        rows = list(session.scalars(stmt.order_by(Entity.name).limit(limit)).all())

    hits: list[RegistrySearchHit] = []
    for entity in rows:
        exact = (
            entity.name == query
            or entity.uscc == query
            or entity.lei == query.strip().upper()
            or entity.hk_cr_no == query
        )
        hits.append(
            RegistrySearchHit(
                entity_id=entity.id,
                name=entity.name,
                uscc=entity.uscc,
                lei=entity.lei,
                hk_cr_no=entity.hk_cr_no,
                provider=RegistryProvider.model_validate("document"),
                confidence="1" if exact else "0.5",
            )
        )
    return hits


def _gleif_hits(provider: GleifProvider, query: str, query_type: str, limit: int) -> list[RegistrySearchHit]:
    if query_type == "lei":
        response = provider.client.get(
            f"{GLEIF_API_BASE}/lei-records/{query.strip().upper()}", headers=GLEIF_HEADERS
        )
        if response.status_code == 404:
            return []
        if response.status_code >= 400:
            raise TransientError(f"gleif search: HTTP {response.status_code}")
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        records = [data] if isinstance(data, dict) else []
    else:
        response = provider.client.get(
            f"{GLEIF_API_BASE}/lei-records",
            params={"filter[fulltext]": query, "page[size]": str(min(limit, 10))},
            headers=GLEIF_HEADERS,
        )
        if response.status_code >= 400:
            raise TransientError(f"gleif search: HTTP {response.status_code}")
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        records = data if isinstance(data, list) else []

    hits: list[RegistrySearchHit] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        attributes = record.get("attributes")
        if not isinstance(attributes, dict):
            continue
        entity_attributes = attributes.get("entity")
        if not isinstance(entity_attributes, dict):
            continue
        legal_name = entity_attributes.get("legalName")
        name = legal_name.get("name") if isinstance(legal_name, dict) else None
        if not isinstance(name, str) or not name:
            continue
        lei = attributes.get("lei") or record.get("id")
        status = entity_attributes.get("status")
        hits.append(
            RegistrySearchHit(
                entity_id=None,
                name=name,
                uscc=None,
                lei=str(lei) if lei else None,
                hk_cr_no=None,
                provider=RegistryProvider.model_validate("gleif"),
                confidence="0.5",
                registered_address=_gleif_address(entity_attributes),
                status_text=str(status) if status else None,
            )
        )
        if len(hits) >= limit:
            break
    return hits


def _gleif_address(entity_attributes: dict[str, Any]) -> str | None:
    address = entity_attributes.get("legalAddress") or entity_attributes.get("headquartersAddress")
    if not isinstance(address, dict):
        return None
    parts: list[str] = []
    lines = address.get("addressLines")
    if isinstance(lines, list):
        parts.extend(str(line) for line in lines if line)
    for key in ("city", "region", "postalCode", "country"):
        value = address.get(key)
        if value:
            parts.append(str(value))
    return ", ".join(parts) if parts else None


def _skips(items: list[Any]) -> list[SkippedProvider]:
    return [_skip(item.provider, item.reason) for item in items]


def _skip(provider: str, reason: str) -> SkippedProvider:
    return SkippedProvider(
        provider=RegistryProvider.model_validate(provider),
        reason=reason,  # type: ignore[arg-type]
    )


__all__ = ["router"]
