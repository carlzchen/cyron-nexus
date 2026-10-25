"""Celery application (architecture.md 4.9). Planner-owned configuration."""

from __future__ import annotations

from celery import Celery
from kombu import Exchange, Queue

from nexus_common.config import get_settings
from nexus_contracts.constants import QUEUES, TASK_NAMES

_s = get_settings()
DLX = Exchange("nexus.dlx", type="direct")

app = Celery("nexus", broker=_s.broker_url, backend=_s.redis_url)
app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    result_expires=7 * 24 * 3600,
    task_queues=[
        Queue(
            q,
            Exchange("nexus", type="direct"),
            routing_key=q,
            queue_arguments={"x-dead-letter-exchange": "nexus.dlx", "x-dead-letter-routing-key": f"{q}.dead"},
        )
        for q in QUEUES
    ]
    + [Queue(f"{q}.dead", DLX, routing_key=f"{q}.dead") for q in QUEUES],
    task_routes={name: {"queue": queue, "routing_key": queue} for name, queue in TASK_NAMES.items()},
    task_default_queue="agent",
    broker_connection_retry_on_startup=True,
)
