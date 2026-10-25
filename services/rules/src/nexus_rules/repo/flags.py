"""``flags`` upsert / retire (planning/data-model.md#flags, services/rules/README.md#输出).

Upsert semantics: ``dedupe_key = <rule_id>:<subject>:<object>`` (``<rule_id>:-:-`` for
``data_insufficient``); the partial unique index ``flags_dedupe_uq`` is the conflict target, so a
soft-deleted flag never blocks a fresh insert.

Retire semantics (README / data-model): a live flag whose rule ran again but no longer hit is
- soft-deleted when ``review_status = 'open'``;
- kept when it was already reviewed, because the review must stay attached to its flag.
``still_hit`` is not a column: it is ``flags.rule_run_id == latest succeeded rule_run_id``, i.e. a
hit updates ``rule_run_id`` to the run that confirmed it, a reviewed-and-no-longer-hit flag keeps
pointing at the run that last found it (so the UI can label it "本次运行未再命中").
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from nexus_common.db import Repository
from nexus_common.models import Flag
from nexus_rules.service.engine import EngineResult
from nexus_rules.service.executors import Hit
from nexus_rules.service.loader import Rule, RuleSet

OPEN = "open"
HIT = "hit"
DATA_INSUFFICIENT = "data_insufficient"
#: README#data_insufficient 红旗: severity is fixed, independent of the rule's own severity.
INSUFFICIENT_SEVERITY = "info"


@dataclass(frozen=True)
class FlagWriteResult:
    """What one engine run changed in ``flags`` (mirrors ``RuleRunResult.counts``)."""

    created: int
    updated: int
    retired: int


def dedupe_key_for_hit(hit: Hit) -> str:
    return f"{hit.rule_id}:{hit.subject.id}:{hit.object.id}"


def _path_json(hit: Hit) -> list[dict[str, Any]]:
    return [step.model_dump(mode="json") for step in hit.path]


def _evidence_json(hit: Hit) -> list[dict[str, str]]:
    return [{"fact_id": str(fact_id)} for fact_id in dict.fromkeys(hit.fact_ids)]


class FlagRepo(Repository[Flag]):
    model = Flag

    def live(self, project_id: UUID) -> dict[str, Flag]:
        """Live flags of a project keyed by ``dedupe_key``."""
        rows = self.list(Flag.project_id == project_id)
        return {row.dedupe_key: row for row in rows}

    def apply(
        self,
        *,
        org_id: UUID,
        project_id: UUID,
        rule_run_id: UUID,
        rule_set: RuleSet,
        result: EngineResult,
        degraded_level: int,
    ) -> FlagWriteResult:
        """Upsert this run's flags and retire the ones that stopped hitting."""
        existing = self.live(project_id)
        ran = {coverage.rule_id for coverage in result.coverage}
        keep: set[str] = set()
        created = 0
        updated = 0
        written: set[str] = set()

        for hit in result.hits:
            key = dedupe_key_for_hit(hit)
            rule = rule_set.rule(hit.rule_id)
            is_new = key not in existing and key not in written
            self._upsert(
                key=key,
                org_id=org_id,
                project_id=project_id,
                rule_run_id=rule_run_id,
                rule=rule,
                rule_version=rule_set.version,
                severity=hit.severity,
                outcome=HIT,
                subject_entity_id=hit.subject.id,
                object_entity_id=hit.object.id,
                path=_path_json(hit),
                evidence=_evidence_json(hit),
                missing_requirements=[],
                degraded_level=degraded_level,
            )
            written.add(key)
            keep.add(key)
            created += 1 if is_new else 0
            updated += 0 if is_new else 1

        for insufficient in result.insufficient:
            rule = rule_set.rule(insufficient.rule_id)
            key = insufficient.dedupe_key
            is_new = key not in existing and key not in written
            self._upsert(
                key=key,
                org_id=org_id,
                project_id=project_id,
                rule_run_id=rule_run_id,
                rule=rule,
                rule_version=rule_set.version,
                severity=INSUFFICIENT_SEVERITY,
                outcome=DATA_INSUFFICIENT,
                subject_entity_id=None,
                object_entity_id=None,
                path=[],
                evidence=[],
                missing_requirements=list(insufficient.missing_requirements),
                degraded_level=degraded_level,
            )
            written.add(key)
            keep.add(key)
            created += 1 if is_new else 0
            updated += 0 if is_new else 1

        retired = self._retire(existing, keep=keep, ran=ran)
        return FlagWriteResult(created=created, updated=updated, retired=retired)

    def _upsert(
        self,
        *,
        key: str,
        org_id: UUID,
        project_id: UUID,
        rule_run_id: UUID,
        rule: Rule,
        rule_version: str,
        severity: str,
        outcome: str,
        subject_entity_id: UUID | None,
        object_entity_id: UUID | None,
        path: list[dict[str, Any]],
        evidence: list[dict[str, str]],
        missing_requirements: list[str],
        degraded_level: int,
    ) -> Flag:
        values: dict[str, Any] = {
            "org_id": org_id,
            "project_id": project_id,
            "rule_run_id": rule_run_id,
            "rule_id": rule.id,
            "rule_version": rule_version,
            "severity": severity,
            "outcome": outcome,
            "subject_entity_id": subject_entity_id,
            "object_entity_id": object_entity_id,
            "path": path,
            "evidence": evidence,
            "sac_refs": list(rule.sac_refs),
            "missing_requirements": missing_requirements,
            # Only used on insert: a review must never be reset by a re-run.
            "review_status": OPEN,
            "degraded_level": degraded_level,
            "dedupe_key": key,
        }
        return self.upsert(
            ["project_id", "dedupe_key"],
            values,
            index_where=Flag.is_deleted == 0,
            update_fields=[
                "rule_run_id",
                "rule_version",
                "severity",
                "outcome",
                "subject_entity_id",
                "object_entity_id",
                "path",
                "evidence",
                "sac_refs",
                "missing_requirements",
                "degraded_level",
                "updated_by",
            ],
        )

    def _retire(self, existing: dict[str, Flag], *, keep: set[str], ran: set[str]) -> int:
        """Retire live flags of rules that ran but did not hit this time.

        Flags of rules that were not part of this run (``rule_ids`` subset) are left untouched.
        """
        retired = 0
        for key, row in existing.items():
            if key in keep or row.rule_id not in ran:
                continue
            if row.review_status == OPEN:
                self.soft_delete(row.id)
            retired += 1
        return retired


__all__ = ["FlagRepo", "FlagWriteResult", "dedupe_key_for_hit"]
