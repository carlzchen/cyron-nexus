"""Celery application (architecture.md 4.9). Planner-owned configuration.

- Quorum queues with x-delivery-limit=3: a task whose worker dies (e.g. OOM) is redelivered at most 3 times,
  then dead-lettered to <queue>.dead instead of looping forever (review O2).
- x-consumer-timeout 3h so long acks_late tasks are not redelivered by RabbitMQ after 30 min (review O5).
- soft/hard time limits come from contracts/tasks.yaml (timeout_s, +60s hard).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from celery import Celery, Task, signals
from kombu import Exchange, Queue
from loguru import logger

from nexus_common.config import get_settings
from nexus_common.errors import NexusError, TransientError
from nexus_contracts.constants import QUEUES, TASK_NAMES

_s = get_settings()
_CONTRACT = Path(__file__).resolve().parents[4] / "contracts" / "tasks.yaml"
_tasks = yaml.safe_load(_CONTRACT.read_text(encoding="utf-8"))["tasks"]

EXCHANGE = Exchange("nexus", type="direct")
DLX = Exchange("nexus.dlx", type="direct")


def _queue(name: str) -> Queue:
    return Queue(
        name,
        EXCHANGE,
        routing_key=name,
        queue_arguments={
            "x-queue-type": "quorum",
            "x-delivery-limit": 3,
            "x-consumer-timeout": 3 * 3600 * 1000,
            "x-dead-letter-exchange": "nexus.dlx",
            "x-dead-letter-routing-key": f"{name}.dead",
        },
    )


_ERROR_CODE_BY_NEXUS = {
    "LLM_OUTPUT_INVALID": "llm_output_invalid",
    "LOCAL_MODEL_UNAVAILABLE": "local_model_unavailable",
    "UPSTREAM_UNAVAILABLE": "upstream_unavailable",
}


def _error_code(exc: BaseException) -> str:
    from celery.exceptions import SoftTimeLimitExceeded, TimeLimitExceeded

    if isinstance(exc, (SoftTimeLimitExceeded, TimeLimitExceeded)):
        return "timeout"
    if isinstance(exc, TransientError):
        return "upstream_unavailable"
    if isinstance(exc, NexusError):
        return _ERROR_CODE_BY_NEXUS.get(exc.code, "internal")
    if isinstance(exc, MemoryError):
        return "oom"
    return "internal"


def mark_task_failed(celery_id: str, org_id: str | None, exc: BaseException, dead: bool) -> int:
    """Set the pipeline_tasks row started by this Celery task to failed/dead (rows found via celery_id,
    which nexus_common.tasks.begin records). Returns rows updated. Never raises."""
    if not celery_id or not org_id:
        return 0
    try:
        from sqlalchemy import update

        from nexus_common.db import session_scope
        from nexus_common.models import PipelineTask
        from nexus_common.observability.logging import redact

        with session_scope(uuid.UUID(str(org_id))) as session:
            result = session.execute(
                update(PipelineTask)
                .where(PipelineTask.celery_id == celery_id, PipelineTask.status.in_(("queued", "running")))
                .values(
                    status="dead" if dead else "failed",
                    error_code=_error_code(exc),
                    last_error=redact(f"{type(exc).__name__}: {exc}")[:500],
                    finished_at=datetime.now(UTC),
                    updated_by="svc:celery",
                )
            )
            return int(result.rowcount or 0)  # type: ignore[attr-defined]
    except Exception:
        return 0


class NexusTask(Task):
    """Base task (review X10): TransientError -> exponential-backoff retry (10s base, 300s cap, max_retries from
    contracts/tasks.yaml); final failure -> pipeline_tasks failed (non-transient) or dead (retries exhausted)."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return super().__call__(*args, **kwargs)
        except TransientError as exc:
            max_retries = int(_tasks.get(self.name, {}).get("max_retries", 2))
            if self.request.retries >= max_retries:
                raise
            countdown = min(300, 10 * 2**self.request.retries)
            raise self.retry(exc=exc, countdown=countdown, max_retries=max_retries) from exc

    def _refresh_upload(self, kwargs: Any) -> None:
        if self.name not in {"parse.parse_document", "extract.extract_private_document"}:
            return
        try:
            from nexus_common.upload_status import refresh_upload_status

            refresh_upload_status(uuid.UUID(str(kwargs["org_id"])), uuid.UUID(str(kwargs["document_id"])))
        except Exception as exc:
            # Status is also derived when the upload is read; this callback is best effort.
            logger.warning("could not refresh upload status: {}", type(exc).__name__)

    def on_success(self, retval: Any, task_id: str, args: Any, kwargs: Any) -> None:
        self._refresh_upload(kwargs or {})

    def on_failure(self, exc: BaseException, task_id: str, args: Any, kwargs: Any, einfo: Any) -> None:
        mark_task_failed(task_id, (kwargs or {}).get("org_id"), exc, dead=isinstance(exc, TransientError))
        self._refresh_upload(kwargs or {})


app = Celery("nexus", broker=_s.broker_url, backend=_s.redis_url, task_cls=NexusTask)
app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    worker_detect_quorum_queues=True,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    result_expires=7 * 24 * 3600,
    task_queues=[_queue(q) for q in QUEUES]
    + [Queue(f"{q}.dead", DLX, routing_key=f"{q}.dead") for q in QUEUES],
    task_routes={name: {"queue": queue, "routing_key": queue} for name, queue in TASK_NAMES.items()},
    task_annotations={
        name: {"soft_time_limit": spec["timeout_s"], "time_limit": spec["timeout_s"] + 60}
        for name, spec in _tasks.items()
    },
    task_default_queue="agent_control",
    broker_connection_retry_on_startup=True,
)


@signals.setup_logging.connect
def _setup_logging(**_: object) -> None:  # stop Celery from hijacking the root logger (review O10)
    from nexus_common.observability.logging import setup_logging

    setup_logging(_s.service_name)
