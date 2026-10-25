"""Registry providers. The chain order is fixed by spec 10.2."""

from __future__ import annotations

from pathlib import Path

from nexus_registry.providers.base import NotImplementedProvider, Provider
from nexus_registry.providers.document import DocumentProvider
from nexus_registry.providers.fixture import FixtureProvider


def build_providers(*, env: str, fixture_dir: Path | None = None) -> list[Provider]:
    """Build the provider chain after the cache layer (qcc → akshare → gleif → document → fixture)."""
    return [
        NotImplementedProvider("qcc_mcp"),
        NotImplementedProvider("akshare"),
        NotImplementedProvider("gleif"),
        DocumentProvider(),
        FixtureProvider(fixture_dir),
    ]


__all__ = ["FixtureProvider", "Provider", "build_providers"]
