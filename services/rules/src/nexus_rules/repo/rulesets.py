"""``rule_sets`` access (planning/data-model.md#rule_sets).

The table is written by ``nexus_common.bootstrap.load_rulesets`` only; the service is read-only.
``definition`` holds the YAML text, ``sha256`` is what the export manifest records.
"""

from __future__ import annotations

from nexus_common.db import Repository
from nexus_common.models import RuleSet


class RuleSetRepo(Repository[RuleSet]):
    model = RuleSet

    def active(self) -> list[RuleSet]:
        """Every active rule set (at most one version per code, enforced by a partial unique index)."""
        return self.list(RuleSet.is_active.is_(True), order_by=(RuleSet.code,))

    def active_by_code(self, code: str) -> RuleSet | None:
        rows = self.list(RuleSet.code == code, RuleSet.is_active.is_(True), limit=1)
        return rows[0] if rows else None


__all__ = ["RuleSetRepo"]
