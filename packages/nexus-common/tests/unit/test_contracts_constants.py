"""T65: `nexus_contracts.constants` must mirror `contracts/tasks.yaml` (planner-delegated contract sync).

The constants are hand-maintained, so this file is the guard that keeps them aligned with the contract in both
directions: a missing task name makes `run_step` raise KeyError on the first dispatch, a missing queue makes Celery
drop messages silently, and a missing breaker name makes the first upstream call raise ValueError.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml

from nexus_common.http import client
from nexus_common.resilience import breaker, reset_breakers
from nexus_common.tasks import task_key
from nexus_contracts import BREAKER_NAMES, QUEUES, TASK_NAMES

ROOT = Path(__file__).resolve().parents[4]
CONTRACT = ROOT / "contracts" / "tasks.yaml"

#: Platform-scoped tasks (vault purge, eval) have no project; the contract asks for the all-zero UUID placeholder.
PLATFORM_PROJECT_ID = uuid.UUID(int=0)
PLATFORM_TASKS = frozenset({"vault.purge_expired", "eval.run_suite"})

#: Tasks introduced by M2–M4; they must exist with exactly these queues (contracts/tasks.yaml).
NEW_TASKS: dict[str, str] = {
    "vault.import_document": "vault",
    "vault.purge_expired": "vault",
    "extract.extract_private_document": "extract",
    "agent.draft_export": "agent_control",
    "eval.run_suite": "agent_control",
}


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys: PyYAML would silently keep the last of two same-named tasks."""


def _construct_unique_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in mapping:
            raise ValueError(f"duplicate key {key!r} in {CONTRACT.name}")
        mapping[key] = loader.construct_object(value_node, deep=True)
    return mapping


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _load_tasks(text: str | None = None) -> dict[str, Any]:
    """Parse `contracts/tasks.yaml` (or `text`) and return its `tasks` mapping, rejecting duplicate names."""
    raw = CONTRACT.read_text(encoding="utf-8") if text is None else text
    tasks: dict[str, Any] = yaml.load(raw, Loader=_UniqueKeyLoader)["tasks"]
    return tasks


def test_task_names_match_contract() -> None:
    """AC1: name → queue is identical in both directions — no task missing, no task extra."""
    contract = {name: spec["queue"] for name, spec in _load_tasks().items()}
    assert TASK_NAMES == contract


def test_task_names_include_the_new_tasks() -> None:
    """AC1: the M2–M4 tasks are present and routed to the queue the contract names."""
    for name, queue in NEW_TASKS.items():
        assert TASK_NAMES.get(name) == queue, name


def test_task_names_queues_known() -> None:
    """Edge: a queue absent from QUEUES is dropped by Celery, so both sides must only use declared queues."""
    assert set(TASK_NAMES.values()) <= set(QUEUES)
    assert {spec["queue"] for spec in _load_tasks().values()} <= set(QUEUES)


def test_duplicate_task_names_are_rejected() -> None:
    """Edge: a task declared twice must fail the comparison instead of silently keeping one definition."""
    duplicated = "tasks:\n  vault.purge_expired: {queue: vault}\n  vault.purge_expired: {queue: extract}\n"
    with pytest.raises(ValueError, match=r"vault\.purge_expired"):
        _load_tasks(duplicated)


def test_breaker_names() -> None:
    """AC2: opa / nacos / akshare / gleif all have a breaker name (T50 / T58 / T52)."""
    for name in ("opa", "nacos", "akshare", "gleif"):
        assert name in BREAKER_NAMES, name


def test_breaker_names_include_the_m2m4_dependencies() -> None:
    """AC2: `http.client("opa")` and `breaker("nacos")` must no longer raise ValueError."""
    try:
        with client("opa", base_url="http://opa.invalid") as opa:
            assert str(opa.base_url) == "http://opa.invalid"
        reset_breakers()
        assert breaker("nacos").name == "nacos"
    finally:
        # Do not leave breaker objects from this test cached for the rest of the process.
        reset_breakers()


def test_task_keys_render() -> None:
    """AC3: every contract `task_key` renders from the test_task_key placeholders and starts with project_id."""
    tasks = _load_tasks()
    digest_values = {
        "run_no": 1,
        "document_id": str(uuid.uuid4()),
        "facts_digest": "a" * 16,
        "entities_digest": "b" * 16,
        "inputs_digest": "c" * 16,
        "resume_seq": 1,
        "refresh_id": str(uuid.uuid4()),
    }

    assert tasks, "contracts/tasks.yaml must declare tasks"
    for name, spec in tasks.items():
        project_id = PLATFORM_PROJECT_ID if name in PLATFORM_TASKS else uuid.uuid4()
        rendered = task_key(spec["task_key"], project_id=project_id, version=spec["version"], **digest_values)
        assert rendered.startswith(f"{project_id}:"), name
        assert "{" not in rendered, name
        assert "}" not in rendered, name
