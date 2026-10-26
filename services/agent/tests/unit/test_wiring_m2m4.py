"""T63 接线：agent 的 M2–M4 路由与两个新 Celery 任务。

Acceptance criteria
-------------------
* AC1 — contracts/internal.yaml 的每个 ``/internal/agent`` 路径都挂在 app 上（exports、templates、
  qa、eval），且 operationId 与契约一致。
* AC2 — ``agent.draft_export`` 与 ``eval.run_suite`` 已注册，参数名（公共参数 + 任务专有参数）
  与 contracts/tasks.yaml 完全一致。
* AC3 — M1 的 ``agent.run_project`` / ``agent.resume_project`` 任务与三条 M1 路由保持原样。

Edge cases
----------
* ``nexus_agent.eval_runner`` 导入失败 → ``eval.run_suite`` 失败且映射到 error_code=internal，
  其他任务仍然注册。
* 同名任务重复注册会让 Celery 静默覆盖 → 断言源码里没有重复的 ``@app.task(name=...)``，
  且每个名字只对应一个注册对象。
"""

from __future__ import annotations

import ast
import inspect
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml
from celery import Task

from nexus_agent import tasks
from nexus_agent.app import CONTRACT_OPERATION_IDS, create_app
from nexus_common.celery_app import _error_code, app
from nexus_common.errors import NexusError
from nexus_contracts.constants import TASK_NAMES

ROOT = Path(__file__).resolve().parents[4]
CONTRACTS = ROOT / "contracts"
TASKS_SOURCE = Path(tasks.__file__)

M1_TASK_NAMES = ("agent.run_project", "agent.resume_project")
NEW_TASK_NAMES = ("agent.draft_export", "eval.run_suite")
HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete"})


def _internal_contract() -> dict[str, Any]:
    return yaml.safe_load((CONTRACTS / "internal.yaml").read_text(encoding="utf-8"))


def _tasks_contract() -> dict[str, Any]:
    return yaml.safe_load((CONTRACTS / "tasks.yaml").read_text(encoding="utf-8"))


def _agent_contract_operations() -> dict[tuple[str, str], str]:
    """(method, path) -> operationId for every agent path in contracts/internal.yaml."""
    operations: dict[tuple[str, str], str] = {}
    for path, item in _internal_contract()["paths"].items():
        if not path.startswith("/internal/agent"):
            continue
        for method, operation in item.items():
            if method.lower() in HTTP_METHODS:
                operations[(method.upper(), path)] = operation["operationId"]
    return operations


def _openapi_operations() -> dict[tuple[str, str], str]:
    schema = create_app().openapi()
    operations: dict[tuple[str, str], str] = {}
    for path, item in schema["paths"].items():
        if not path.startswith("/internal/agent"):
            continue
        for method, operation in item.items():
            if method.lower() in HTTP_METHODS:
                operations[(method.upper(), path)] = operation["operationId"]
    return operations


def _registered_params(name: str) -> set[str]:
    task = app.tasks[name]
    return set(inspect.signature(task.run).parameters)


def _contract_params(spec: dict[str, Any], name: str) -> set[str]:
    task_spec = spec["tasks"][name]
    return set(spec["common_args"]) | set(task_spec.get("args") or {})


# --------------------------------------------------------------------------- AC1


def test_routes_mounted() -> None:
    """Every agent path of contracts/internal.yaml is served, including the eval route (AC1)."""
    contract = _agent_contract_operations()
    mounted = _openapi_operations()

    assert contract, "contracts/internal.yaml has no /internal/agent paths"
    missing = sorted(set(contract) - set(mounted))
    assert missing == [], f"agent routes missing from app: {missing}"

    # The four M2–M4 groups required by AC1, named explicitly so a path rename is caught here.
    for path in (
        "/internal/agent/projects/{project_id}/exports",
        "/internal/agent/templates",
        "/internal/agent/projects/{project_id}/qa",
        "/internal/agent/eval/runs",
    ):
        assert path in {route_path for _, route_path in mounted}


def test_operation_ids_match_contract() -> None:
    """Paths and operationIds are taken verbatim from contracts/internal.yaml (AC1)."""
    contract = _agent_contract_operations()
    mounted = _openapi_operations()

    assert mounted == contract
    # The helper used by create_app must cover exactly the same operations as the live schema.
    assert set(CONTRACT_OPERATION_IDS) == set(contract)


# --------------------------------------------------------------------------- AC2


@pytest.mark.parametrize("name", NEW_TASK_NAMES)
def test_tasks_registered(name: str) -> None:
    """The new tasks exist under their contract names/queues with the contract's parameter names."""
    spec = _tasks_contract()
    assert name in app.tasks, f"{name} is not registered on the Celery app"
    assert name in TASK_NAMES, f"{name} is missing from nexus_contracts.constants.TASK_NAMES"
    assert TASK_NAMES[name] == spec["tasks"][name]["queue"]
    assert _registered_params(name) == _contract_params(spec, name)


def test_draft_export_is_wired_to_the_task_registry() -> None:
    assert tasks.draft_export == app.tasks["agent.draft_export"]
    assert app.tasks["agent.draft_export"].name == "agent.draft_export"


def test_eval_run_suite_is_wired_to_the_task_registry() -> None:
    assert tasks.eval_run_suite == app.tasks["eval.run_suite"]
    assert app.tasks["eval.run_suite"].name == "eval.run_suite"


# --------------------------------------------------------------------------- AC3


@pytest.mark.parametrize("name", M1_TASK_NAMES)
def test_m1_tasks_unchanged(name: str) -> None:
    """The M1 tasks keep their names, queues and parameter names (wiring must not alter behaviour)."""
    spec = _tasks_contract()
    assert name in app.tasks
    assert TASK_NAMES[name] == spec["tasks"][name]["queue"]
    assert _registered_params(name) == _contract_params(spec, name)


def test_m1_routes_unchanged() -> None:
    contract = _agent_contract_operations()
    mounted = _openapi_operations()
    for path in (
        "/internal/agent/projects/{project_id}/runs",
        "/internal/agent/projects/{project_id}/review:complete",
        "/internal/agent/projects/{project_id}/rerun-rules",
    ):
        assert mounted[("POST", path)] == contract[("POST", path)]


# --------------------------------------------------------------------------- edge cases


def test_eval_runner_import_failure_is_internal_and_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken eval_runner fails only eval.run_suite, as error_code=internal; other tasks stay registered."""
    # ``None`` in sys.modules makes the deferred import inside the task raise ImportError.
    monkeypatch.setitem(sys.modules, "nexus_agent.eval_runner", None)

    with pytest.raises(NexusError) as caught:
        tasks.eval_run_suite.run(
            org_id=str(uuid.uuid4()),
            actor="svc:eval",
            project_id=str(uuid.UUID(int=0)),
            run_no=1,
            trace_id="test-trace",
            suite="E2",
            dataset_version="2026-10",
            config={},
        )

    assert caught.value.code == "INTERNAL_ERROR"
    assert caught.value.status == 500
    assert _error_code(caught.value) == "internal"
    # Registration of the remaining tasks is untouched by the failed import.
    for name in (*M1_TASK_NAMES, *NEW_TASK_NAMES):
        assert name in app.tasks


def test_no_duplicate_task_registration() -> None:
    """No @app.task(name=...) appears twice; each declared name maps to exactly one object."""
    tree = ast.parse(TASKS_SOURCE.read_text(encoding="utf-8"))
    declared: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            for keyword in decorator.keywords:
                if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                    declared.append(str(keyword.value.value))

    assert declared, "no Celery task declarations found"
    assert len(declared) == len(set(declared)), f"duplicate task names: {declared}"

    registered: dict[str, Task] = {
        value.name: value for value in vars(tasks).values() if isinstance(value, Task)
    }
    assert sorted(registered) == sorted(declared)
    for name, task in registered.items():
        assert app.tasks[name] == task
