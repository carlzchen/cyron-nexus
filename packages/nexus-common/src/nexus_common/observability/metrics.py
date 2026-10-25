"""Predefined Prometheus metrics (architecture.md 4.5). Services must not define metrics with these names."""

from prometheus_client import Counter, Gauge, Histogram

HTTP_REQUESTS = Counter(
    "nexus_http_requests_total", "HTTP requests", ["service", "route", "method", "status"]
)
HTTP_SECONDS = Histogram("nexus_http_request_seconds", "HTTP request latency", ["service", "route", "method"])
BREAKER_STATE = Gauge("nexus_breaker_state", "Breaker state (0 closed, 1 half-open, 2 open)", ["name"])
DEGRADE_EVENTS = Counter("nexus_degrade_events_total", "Degradation events", ["level", "reason"])
QUOTA_REMAINING = Gauge("nexus_provider_quota_remaining", "Remaining provider quota today", ["provider"])
CELERY_TASK_SECONDS = Histogram("nexus_celery_task_seconds", "Celery task duration", ["task", "outcome"])
