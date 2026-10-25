"""Project lookup for internal rules calls (contracts/internal.yaml: 404 on unknown project)."""

from __future__ import annotations

from uuid import UUID

from nexus_common.db import Repository
from nexus_common.errors import NexusError
from nexus_common.models import Project


class ProjectRepo(Repository[Project]):
    model = Project

    def require(self, project_id: UUID) -> Project:
        """Return the project or raise ``PROJECT_NOT_FOUND``.

        The session is bound to the principal's org, so RLS makes another org's project
        indistinguishable from a non-existent one (constitution #7: no existence leak).
        """
        project = self.get(project_id)
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", str(project_id))
        return project


__all__ = ["ProjectRepo"]
