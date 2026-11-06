"""agent FastAPI app: every ``/internal/agent`` route of contracts/internal.yaml.

M1 routes live in ``routers/runs.py`` (planner-owned); T56 added ``exports``/``templates``, T62 added
``qa`` and T63 mounts them here together with ``eval`` (contracts/internal.yaml#/paths).

The eval router is defined in this module because no service module owns it: it only unpacks the
request, enqueues ``eval.run_suite`` on the ``agent_control`` queue and returns the task id (the
evaluation itself — datasets, metrics, ``eval_runs``/``eval_cases`` — belongs to
``nexus_agent.eval_runner``, imported inside the Celery task, never at app import time).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI

from nexus_agent.routers import exports, qa, quick, runs, templates
from nexus_common.auth import Principal, internal_principal
from nexus_common.context import trace_id_var
from nexus_common.health import standard_checks
from nexus_common.http import create_service_app
from nexus_contracts.generated.internal import EvalRunAccepted, EvalRunRequest

#: Platform-scope placeholder for tasks that are not attached to a project (contracts/tasks.yaml).
PLATFORM_PROJECT_ID = uuid.UUID(int=0)
#: Audit actor mandated by contracts/tasks.yaml#eval.run_suite.
EVAL_ACTOR = "svc:eval"
EVAL_QUEUE = "agent_control"

#: operationId per (method, path) from contracts/internal.yaml. FastAPI derives the id from the function
#: name by default, so the contract ids are assigned to the router entries before they are mounted.
CONTRACT_OPERATION_IDS: dict[tuple[str, str], str] = {
    ("GET", "/internal/agent/quick"): "agentQuickReport",
    ("POST", "/internal/agent/projects/{project_id}/runs"): "agentStartRun",
    ("POST", "/internal/agent/projects/{project_id}/review:complete"): "agentCompleteReview",
    ("POST", "/internal/agent/projects/{project_id}/rerun-rules"): "agentRerunRules",
    ("POST", "/internal/agent/projects/{project_id}/exports"): "agentBuildExport",
    ("POST", "/internal/agent/templates"): "agentValidateTemplate",
    ("POST", "/internal/agent/projects/{project_id}/qa"): "agentAnswerQuestion",
    ("POST", "/internal/agent/eval/runs"): "agentStartEvalRun",
}

eval_router = APIRouter(tags=["agent"])


def _eval_config(body: EvalRunRequest, principal: Principal) -> dict[str, object]:
    """Merge the HTTP-only fields into the free-form task config (eval_runner reads them from there)."""
    config: dict[str, object] = dict(body.config or {})
    if body.model_version_id is not None:
        config["model_version_id"] = str(body.model_version_id)
    config.setdefault("requested_by", body.requested_by or principal.actor or EVAL_ACTOR)
    return config


@eval_router.post(
    "/internal/agent/eval/runs",
    status_code=202,
    response_model=EvalRunAccepted,
)
def start_eval_run(
    body: EvalRunRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> EvalRunAccepted:
    """operationId agentStartEvalRun: enqueue ``eval.run_suite`` (platform scope, no pipeline_tasks)."""
    from nexus_agent import tasks as agent_tasks

    async_result = agent_tasks.eval_run_suite.apply_async(
        kwargs={
            "org_id": str(principal.org_id),
            "actor": EVAL_ACTOR,
            "project_id": str(PLATFORM_PROJECT_ID),
            "run_no": 1,
            "trace_id": trace_id_var.get(),
            "suite": body.suite,
            "dataset_version": body.dataset_version,
            "config": _eval_config(body, principal),
        },
        queue=EVAL_QUEUE,
    )
    return EvalRunAccepted(
        run_id=uuid.UUID(str(async_result.id)),
        suite=body.suite,
        status="running",
    )


def _apply_contract_operation_ids(*routers: APIRouter) -> None:
    """Set the contract operationId on the ``APIRoute`` objects of each mounted router.

    FastAPI 0.162 keeps included routers as wrappers in ``app.routes``, so the ids are assigned on the
    router entries themselves before mounting (``openapi()`` reads ``route.operation_id``).
    """
    for router in routers:
        for route in router.routes:
            path = getattr(route, "path", None)
            if path is None:
                continue
            for method in getattr(route, "methods", None) or ():
                operation_id = CONTRACT_OPERATION_IDS.get((method, path))
                if operation_id is not None:
                    route.operation_id = operation_id  # type: ignore[attr-defined]


def create_app() -> FastAPI:
    service_routers = (
        runs.router,
        exports.router,
        templates.router,
        qa.router,
        quick.router,
        eval_router,
    )
    _apply_contract_operation_ids(*service_routers)
    return create_service_app(
        "agent",
        readiness_checks=standard_checks(),
        routers=[(router, "") for router in service_routers],
    )


app = create_app()
