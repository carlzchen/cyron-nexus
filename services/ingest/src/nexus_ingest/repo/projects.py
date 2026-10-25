"""Projects repository (strict org table, data-model.md#projects)."""

from __future__ import annotations

import uuid

from nexus_common.context import actor_var
from nexus_common.db import Repository
from nexus_common.errors import NexusError
from nexus_common.models import Project


class ProjectRepo(Repository[Project]):
    model = Project

    def get_or_404(self, project_id: uuid.UUID) -> Project:
        project = self.get(project_id)
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")
        return project

    def mark_incomplete(self, project_id: uuid.UUID) -> Project:
        """A run with missing files makes the project's completeness `incomplete`."""
        project = self.get_or_404(project_id)
        if project.completeness != "incomplete":
            project.completeness = "incomplete"
            project.updated_by = actor_var.get()
            self.session.flush()
        return project
