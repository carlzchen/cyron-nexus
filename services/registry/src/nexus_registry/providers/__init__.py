"""Registry providers. The chain order is fixed by spec 10.2."""

from __future__ import annotations

import uuid
from pathlib import Path

from nexus_registry.providers.akshare import AkshareProvider
from nexus_registry.providers.base import Provider
from nexus_registry.providers.document import DocumentProvider
from nexus_registry.providers.fixture import FixtureProvider
from nexus_registry.providers.gleif import GleifProvider
from nexus_registry.providers.qcc import QccProvider


def build_providers(
    *, env: str, fixture_dir: Path | None = None, org_id: uuid.UUID | None = None
) -> list[Provider]:
    """Build the provider chain after the cache layer (qcc → akshare → gleif → document → fixture)."""
    return [
        QccProvider(org_id=org_id),
        AkshareProvider(org_id=org_id),
        GleifProvider(),
        DocumentProvider(),
        FixtureProvider(fixture_dir),
    ]


__all__ = ["FixtureProvider", "Provider", "build_providers"]
