"""Provider protocol for the registry data chain (spec 10.2)."""

from __future__ import annotations

from typing import Any, Protocol

from sqlalchemy.orm import Session

from nexus_registry.service.types import EntityView, FactKind, ProviderName, SkipReason


class Provider(Protocol):
    """One layer of the chain. `skip_reason` decides without side effects whether the layer runs."""

    name: ProviderName

    def skip_reason(self, *, private_entity: bool, env: str) -> SkipReason | None:
        """Return why this provider must not be called for this entity/environment, else None."""
        ...

    def fetch(self, *, entity: EntityView, fact_kind: FactKind, session: Session) -> dict[str, Any] | None:
        """Return a registry fact payload for `fact_kind`, or None when this layer has nothing."""
        ...


class NotImplementedProvider:
    """qcc_mcp / akshare / gleif: contract-visible layers that are M2/M3 work."""

    def __init__(self, name: ProviderName) -> None:
        self.name = name

    def skip_reason(self, *, private_entity: bool, env: str) -> SkipReason | None:
        if private_entity:
            return "private_entity"
        return "not_implemented"

    def fetch(self, *, entity: EntityView, fact_kind: FactKind, session: Session) -> dict[str, Any] | None:
        return None
