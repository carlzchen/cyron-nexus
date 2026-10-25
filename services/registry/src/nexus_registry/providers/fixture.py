"""Fixture layer: synthetic registry facts for CI and offline development (spec 10.2 layer 6).

Files live in `providers/fixtures/*.json` and are only read when NEXUS_ENV is dev or test.
Format:

    {"entities": [
        {"name": "...", "uscc": "...", "entity_id": "<uuid, optional>",
         "facts": {"basic": {...}, "shareholder": {...}}}
    ]}
"""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy.orm import Session

from nexus_registry.service.types import EntityView, FactKind, ProviderName, SkipReason

DEFAULT_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
ENABLED_ENVS = frozenset({"dev", "test"})


class FixtureProvider:
    """Deterministic offline registry data, keyed by USCC, entity id, then exact name."""

    name: ProviderName = "fixture"

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or DEFAULT_FIXTURE_DIR

    def skip_reason(self, *, private_entity: bool, env: str) -> SkipReason | None:
        if env not in ENABLED_ENVS:
            return "disabled"
        return None

    def fetch(self, *, entity: EntityView, fact_kind: FactKind, session: Session) -> dict[str, Any] | None:
        for entry in self._entries():
            if not _matches(entry, entity):
                continue
            facts = entry.get("facts")
            if not isinstance(facts, dict):
                continue
            payload = facts.get(fact_kind)
            if isinstance(payload, dict):
                return copy.deepcopy(payload)
        return None

    def _entries(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        if not self.directory.is_dir():
            return entries
        for path in sorted(self.directory.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                logger.warning("registry fixture {path} is not valid JSON; ignoring", path=str(path))
                continue
            raw = data.get("entities") if isinstance(data, dict) else data
            if not isinstance(raw, list):
                logger.warning("registry fixture {path} has no entities list; ignoring", path=str(path))
                continue
            entries.extend(item for item in raw if isinstance(item, dict))
        return entries


def _matches(entry: dict[str, Any], entity: EntityView) -> bool:
    raw_id = entry.get("entity_id")
    if raw_id is not None:
        try:
            if uuid.UUID(str(raw_id)) == entity.id:
                return True
        except ValueError:
            return False
        return False
    uscc = entry.get("uscc")
    if isinstance(uscc, str) and uscc:
        return entity.uscc == uscc
    name = entry.get("name")
    return isinstance(name, str) and name == entity.name
