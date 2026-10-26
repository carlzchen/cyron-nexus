"""Predefined Prometheus metrics (architecture.md 4.5). Services must not define metrics with these names."""

from prometheus_client import Counter, Gauge, Histogram


def _gauge(name: str, description: str, label_names: tuple[str, ...]) -> Gauge:
    """Build a gauge through a factory (keeps registration in one place)."""
    return Gauge(name, description, label_names)


HTTP_REQUESTS = Counter(
    "nexus_http_requests_total", "HTTP requests", ["service", "route", "method", "status"]
)
HTTP_SECONDS = Histogram("nexus_http_request_seconds", "HTTP request latency", ["service", "route", "method"])
BREAKER_STATE = Gauge("nexus_breaker_state", "Breaker state (0 closed, 1 half-open, 2 open)", ["name"])
DEGRADE_EVENTS = Counter("nexus_degrade_events_total", "Degradation events", ["level", "reason"])
QUOTA_REMAINING = Gauge("nexus_provider_quota_remaining", "Remaining provider quota today", ["provider"])
# Collected periodically by a worker (Celery inspect / RabbitMQ management); never per request.
CELERY_QUEUE_DEPTH = _gauge("nexus_celery_queue_depth", "Messages waiting in a Celery queue", ("queue",))
CELERY_TASK_SECONDS = Histogram("nexus_celery_task_seconds", "Celery task duration", ["task", "outcome"])

#: Names owned by this module. Tests assert they are unique in the default Prometheus registry.
METRIC_NAMES: tuple[str, ...] = (
    "nexus_http_requests_total",
    "nexus_http_request_seconds",
    "nexus_breaker_state",
    "nexus_degrade_events_total",
    "nexus_provider_quota_remaining",
    "nexus_celery_queue_depth",
    "nexus_celery_task_seconds",
)


def set_provider_quota(provider: str, remaining: int | float) -> None:
    """Update the quota gauge (called by the registry adapters after every provider call)."""
    QUOTA_REMAINING.labels(provider=provider).set(remaining)


def set_queue_depth(queue: str, depth: int) -> None:
    """Update the queue-depth gauge (called by the periodic worker collector, not per message)."""
    CELERY_QUEUE_DEPTH.labels(queue=queue).set(depth)
