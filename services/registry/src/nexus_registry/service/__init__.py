"""Registry business logic (routers → service → providers)."""

from nexus_registry.service.enrich import enrich_project
from nexus_registry.service.lookup import lookup

__all__ = ["enrich_project", "lookup"]
