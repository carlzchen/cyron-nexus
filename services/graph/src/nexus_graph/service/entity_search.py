"""Entity search for US-09 (``GET /internal/graph/entities/search``).

Unique company ids (USCC / LEI / HK company number) and exact names/aliases come first;
everything else is ranked by a name/alias fuzzy score.  Candidates are never merged by
name: two distinct entities called "张伟" are returned as two rows (D11 / boundary 1).
"""

from __future__ import annotations

import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from nexus_common.db import session_scope
from nexus_common.models import Entity, EntityAlias
from nexus_contracts.generated.internal import EntityRef

FUZZY_THRESHOLD = 70.0
CANDIDATE_LIMIT = 500
#: Exact unique-number matches always sort before name/alias matches.
_NUMBER_SCORE = 110.0
_EXACT_SCORE = 100.0


def _fuzzy_ratio(left: str, right: str) -> float:
    """rapidfuzz WRatio; falls back to difflib when the service image lacks the package."""
    try:
        from rapidfuzz import fuzz
    except ImportError:  # pragma: no cover - workspace/CI always has rapidfuzz installed
        from difflib import SequenceMatcher

        return SequenceMatcher(None, left, right).ratio() * 100
    return float(fuzz.WRatio(left, right))


@dataclass(frozen=True)
class SearchCandidate:
    """One entity plus every alias that may match the query."""

    id: uuid.UUID
    kind: str
    name: str
    uscc: str | None = None
    lei: str | None = None
    hk_cr_no: str | None = None
    aliases: tuple[str, ...] = field(default_factory=tuple)


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _score(candidate: SearchCandidate, query: str) -> float:
    numbers = (candidate.uscc, candidate.lei, candidate.hk_cr_no)
    if any(number == query for number in numbers):
        return _NUMBER_SCORE

    texts = (candidate.name, *candidate.aliases)
    if any(_normalize(text) == query for text in texts):
        return _EXACT_SCORE
    return max((_fuzzy_ratio(query, _normalize(text)) for text in texts), default=0.0)


def rank_candidates(
    candidates: Sequence[SearchCandidate],
    query: str,
    *,
    limit: int = 20,
) -> list[EntityRef]:
    """Rank already-loaded candidates; distinct ids with the same name stay separate."""
    normalized = _normalize(query)
    if not normalized:
        return []

    scored: list[tuple[float, SearchCandidate]] = []
    for candidate in candidates:
        score = _score(candidate, normalized)
        if score < FUZZY_THRESHOLD:
            continue
        scored.append((score, candidate))

    # Stable, deterministic ordering: score desc, canonical name, entity id.
    scored.sort(key=lambda item: (-item[0], item[1].name, str(item[1].id)))
    return [
        EntityRef.model_validate(
            {
                "id": candidate.id,
                "kind": candidate.kind,
                "name": candidate.name,
                "uscc": candidate.uscc,
            }
        )
        for _, candidate in scored[: max(0, limit)]
    ]


def _load_candidates(session: Session, query: str, kind: str | None) -> list[SearchCandidate]:
    """Load a bounded candidate set: exact ids, name/alias substrings, then fuzzy fallback."""
    pattern = f"%{_escape_like(query)}%"
    base = [Entity.is_deleted == 0]
    if kind is not None:
        base.append(Entity.kind == kind)

    entities: dict[uuid.UUID, Entity] = {}

    exact = session.scalars(
        select(Entity).where(
            *base,
            or_(Entity.uscc == query, Entity.lei == query, Entity.hk_cr_no == query),
        )
    ).all()
    entities.update((entity.id, entity) for entity in exact)

    by_name = session.scalars(
        select(Entity).where(*base, Entity.name.ilike(pattern, escape="\\")).limit(CANDIDATE_LIMIT)
    ).all()
    entities.update((entity.id, entity) for entity in by_name)

    by_alias = session.scalars(
        select(Entity)
        .join(EntityAlias, EntityAlias.entity_id == Entity.id)
        .where(
            *base,
            EntityAlias.is_deleted == 0,
            EntityAlias.alias.ilike(pattern, escape="\\"),
        )
        .limit(CANDIDATE_LIMIT)
    ).all()
    entities.update((entity.id, entity) for entity in by_alias)

    if not entities:
        # A typo may not be a substring of anything; rank a bounded recent slice instead.
        fallback = session.scalars(
            select(Entity).where(*base).order_by(Entity.updated_at.desc()).limit(CANDIDATE_LIMIT)
        ).all()
        entities.update((entity.id, entity) for entity in fallback)

    aliases: dict[uuid.UUID, list[str]] = {}
    if entities:
        rows = session.execute(
            select(EntityAlias.entity_id, EntityAlias.alias).where(
                EntityAlias.entity_id.in_(tuple(entities)),
                EntityAlias.is_deleted == 0,
            )
        ).all()
        for entity_id, alias in rows:
            aliases.setdefault(entity_id, []).append(alias)

    return [
        SearchCandidate(
            id=entity.id,
            kind=entity.kind,
            name=entity.name,
            uscc=entity.uscc,
            lei=entity.lei,
            hk_cr_no=entity.hk_cr_no,
            aliases=tuple(aliases.get(entity.id, ())),
        )
        for entity in entities.values()
    ]


def search_entities(
    *,
    org_id: uuid.UUID,
    q: str,
    kind: str | None = None,
    limit: int = 20,
) -> list[EntityRef]:
    """Search public entities + this organisation's private entities (RLS)."""
    query = _normalize(q)
    if not query:
        return []
    with session_scope(org_id) as session:
        candidates = _load_candidates(session, query, kind)
    return rank_candidates(candidates, query, limit=limit)


def search(q: str, kind: str | None = None, limit: int = 20, *, org_id: uuid.UUID) -> list[EntityRef]:
    """Contract-shaped alias for :func:`search_entities`."""
    return search_entities(org_id=org_id, q=q, kind=kind, limit=limit)
