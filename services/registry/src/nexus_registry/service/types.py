"""Shared value types for the registry data chain (spec 10.2, contracts/internal.yaml)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

FactKind = Literal["basic", "shareholder", "officer", "investment", "ubo", "parent", "change_record"]
ProviderName = Literal["qcc_mcp", "akshare", "gleif", "document", "fixture"]
SkipReason = Literal[
    "disabled",
    "not_applicable",
    "quota_exhausted",
    "circuit_open",
    "rate_limited",
    "error",
    "not_implemented",
    "private_entity",
]

FACT_KINDS: tuple[FactKind, ...] = (
    "basic",
    "shareholder",
    "officer",
    "investment",
    "ubo",
    "parent",
    "change_record",
)

#: Chain order from spec 10.2. Cache is handled by the lookup service before these providers.
PROVIDER_ORDER: tuple[ProviderName, ...] = ("qcc_mcp", "akshare", "gleif", "document", "fixture")
#: Providers that leave the platform boundary and must not be called for private entities (review S9).
EXTERNAL_PROVIDERS: frozenset[ProviderName] = frozenset({"qcc_mcp", "akshare", "gleif"})

#: Only these verification states may feed rule-relevant data (spec 11.2).
VERIFIED_STATUSES: tuple[str, ...] = ("verified", "verified_fuzzy")


@dataclass(frozen=True, slots=True)
class EntityView:
    """The subset of `entities` the registry chain needs."""

    id: uuid.UUID
    org_id: uuid.UUID | None
    kind: str
    name: str
    uscc: str | None
    attrs: dict[str, Any] = field(default_factory=dict)
    lei: str | None = None

    @property
    def is_private(self) -> bool:
        return self.org_id is not None


@dataclass(frozen=True, slots=True)
class Skipped:
    provider: ProviderName
    reason: SkipReason
    detail: str | None = None
