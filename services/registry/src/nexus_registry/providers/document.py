"""Document layer: registry facts already disclosed in prospectuses / inquiry replies (spec 10.2 layer 5)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from nexus_common.models import Fact
from nexus_registry.service.types import (
    VERIFIED_STATUSES,
    EntityView,
    FactKind,
    ProviderName,
    SkipReason,
)

_ATTRIBUTE_FIELDS: tuple[str, ...] = (
    "established_on",
    "registered_address",
    "phone",
    "email",
    "business_scope",
    "deregistered_on",
)
_STATUS_MAP: dict[str, str] = {
    "存续": "active",
    "在业": "active",
    "注销": "deregistered",
    "吊销": "revoked",
    "迁出": "moved_out",
}
_REGISTRY_HOLDER_TYPES: dict[str, str] = {
    "natural_person": "natural_person",
    "company": "company",
    "partnership": "partnership",
}


class DocumentProvider:
    """Build registry payloads from verified `facts`; never calls the network.

    Subject/object conventions follow extract/resolution: shareholder and officer facts have the
    holder/person as subject and the company as object; subsidiary facts have the parent as subject.
    """

    name: ProviderName = "document"

    def skip_reason(self, *, private_entity: bool, env: str) -> SkipReason | None:
        # Disclosed facts are available for public and private entities alike.
        return None

    def fetch(self, *, entity: EntityView, fact_kind: FactKind, session: Session) -> dict[str, Any] | None:
        if fact_kind == "basic":
            return self._basic(entity)
        if fact_kind == "shareholder":
            return self._shareholders(entity, session)
        if fact_kind == "officer":
            return self._officers(entity, session)
        if fact_kind == "investment":
            return self._investments(entity, session)
        # ubo / parent / change_record need paid registry data (M2) or inquiry conclusions.
        return None

    @staticmethod
    def _basic(entity: EntityView) -> dict[str, Any] | None:
        if entity.kind == "person":
            return None
        attrs = entity.attrs or {}
        payload: dict[str, Any] = {"name": entity.name}
        if entity.uscc:
            payload["uscc"] = entity.uscc
        for key in _ATTRIBUTE_FIELDS:
            value = attrs.get(key)
            if isinstance(value, str) and value:
                payload[key] = value
        status_text = attrs.get("status")
        if isinstance(status_text, str) and status_text:
            payload["status_text"] = status_text
            mapped = _STATUS_MAP.get(status_text)
            if mapped:
                payload["status"] = mapped
        legal_rep = attrs.get("legal_rep")
        if isinstance(legal_rep, str) and legal_rep:
            payload["legal_rep"] = legal_rep
        capital = attrs.get("registered_capital")
        if isinstance(capital, dict):
            payload["registered_capital"] = capital
        elif isinstance(capital, str) and _is_decimal(capital):
            payload["registered_capital"] = {
                "value": capital,
                "currency": "CNY",
                "unit_text": "元",
            }
        # A bare name is already known by the caller; leave it to richer layers unless we have
        # something extra to contribute, so the fixture layer still gets a chance in dev/test.
        return payload if len(payload) > 1 else None

    @staticmethod
    def _shareholders(entity: EntityView, session: Session) -> dict[str, Any] | None:
        facts = _facts_for_company(session, "shareholder", entity)
        holders: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for fact in facts:
            payload = fact.payload or {}
            name = payload.get("holder_name")
            holder_type = payload.get("holder_type")
            if not isinstance(name, str) or not name or not isinstance(holder_type, str):
                continue
            ratio = payload.get("ratio")
            ratio_key = str(ratio.get("value")) if isinstance(ratio, dict) and "value" in ratio else ""
            key = (name, holder_type, ratio_key)
            if key in seen:
                continue
            seen.add(key)
            holder: dict[str, Any] = {
                "holder_name": name,
                "holder_type": _REGISTRY_HOLDER_TYPES.get(holder_type, "other"),
            }
            if isinstance(ratio, dict) and "value" in ratio:
                holder["ratio"] = ratio
            uscc = payload.get("holder_uscc")
            if isinstance(uscc, str) and uscc:
                holder["holder_uscc"] = uscc
            holders.append(holder)
        return {"holders": holders} if holders else None

    @staticmethod
    def _officers(entity: EntityView, session: Session) -> dict[str, Any] | None:
        facts = _facts_for_company(session, "officer", entity)
        officers: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for fact in facts:
            payload = fact.payload or {}
            person_name = payload.get("person_name")
            position_text = payload.get("position_text")
            if not isinstance(person_name, str) or not isinstance(position_text, str):
                continue
            if not person_name or not position_text:
                continue
            key = (person_name, position_text)
            if key in seen:
                continue
            seen.add(key)
            officers.append({"person_name": person_name, "position_text": position_text})
        return {"officers": officers} if officers else None

    @staticmethod
    def _investments(entity: EntityView, session: Session) -> dict[str, Any] | None:
        facts = _facts_for_company(session, "subsidiary", entity)
        investees: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for fact in facts:
            payload = fact.payload or {}
            name = payload.get("subsidiary_name")
            if not isinstance(name, str) or not name:
                continue
            ratio = payload.get("ratio")
            ratio_key = str(ratio.get("value")) if isinstance(ratio, dict) and "value" in ratio else ""
            key = (name, ratio_key)
            if key in seen:
                continue
            seen.add(key)
            investee: dict[str, Any] = {"investee_name": name}
            if isinstance(ratio, dict) and "value" in ratio:
                investee["ratio"] = ratio
            uscc = payload.get("subsidiary_uscc")
            if isinstance(uscc, str) and uscc:
                investee["investee_uscc"] = uscc
            investees.append(investee)
        return {"investees": investees} if investees else None


def _facts_for_company(session: Session, kind: str, entity: EntityView) -> list[Fact]:
    """Verified facts about `entity`, matched by resolved id or by the payload's company name."""
    name_column = Fact.payload["company_name"].astext
    if kind == "subsidiary":
        name_column = Fact.payload["parent_name"].astext
        link = Fact.subject_entity_id == entity.id
    else:
        link = Fact.object_entity_id == entity.id
    stmt = (
        select(Fact)
        .where(
            Fact.kind == kind,
            Fact.is_deleted == 0,
            Fact.verify_status.in_(VERIFIED_STATUSES),
            or_(link, name_column == entity.name),
        )
        .order_by(Fact.created_at, Fact.id)
    )
    return list(session.scalars(stmt).all())


def _is_decimal(value: str) -> bool:
    text = value.strip()
    if not text or text[0] == "-":
        return False
    body = text.replace(".", "", 1)
    return body.isdigit()
