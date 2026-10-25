"""loguru JSON logging (architecture.md 4.5). Worker-owned (task common-observability)."""

from __future__ import annotations


def setup_logging(service_name: str) -> None:
    """Configure loguru JSON sink to stdout, intercept stdlib logging (uvicorn, celery, httpx, langchain),
    add context fields (service, trace_id, org_id, project_id, task_id, actor) and the redaction filter
    (ID card numbers, mobile numbers, bank card numbers -> masked). Idempotent."""
    raise NotImplementedError("task common-observability")


def redact(text: str) -> str:
    """Mask PII in a log message (18-digit ID numbers, 11-digit CN mobiles, 16–19 digit card numbers)."""
    raise NotImplementedError("task common-observability")
