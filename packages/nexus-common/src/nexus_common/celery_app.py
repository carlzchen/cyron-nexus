"""Celery application (architecture.md 4.9). Planner-owned configuration.

- Quorum queues with x-delivery-limit=3: a task whose worker dies (e.g. OOM) is redelivered at most 3 times,
  then dead-lettered to <queue>.dead instead of looping forever (review O2).
- x-consumer-timeout 3h so long acks_late tasks are not redelivered by RabbitMQ after 30 min (review O5).
- soft/hard time limits come from contracts/tasks.yaml (timeout_s, +60s hard).
"""

from __future__ import annotations

from pathlib import Path

import yaml
from celery import Celery, signals
from kombu import Exchange, Queue

from nexus_common.config import get_settings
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


app = Celery("nexus", broker=_s.broker_url, backend=_s.redis_url)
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
