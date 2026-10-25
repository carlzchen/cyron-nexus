"""loguru JSON logging (architecture.md 4.5). Planner-owned (implemented after review O10)."""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

from loguru import logger

from nexus_common.context import current

_PATTERNS = [
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "[ID]"),  # CN resident ID
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[MOBILE]"),  # CN mobile
    (re.compile(r"(?<!\d)(?:\d[ -]?){12,24}\d(?!\d)"), "[ACCOUNT]"),  # bank card / corporate account
]
_configured = False


def redact(text: str) -> str:
    """Mask PII in a log message (ID numbers, CN mobiles, 13-25 digit account numbers incl. separators)."""
    for pat, repl in _PATTERNS:
        text = pat.sub(repl, text)
    return text


class _Intercept(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        logger.opt(depth=6, exception=record.exc_info).log(level, record.getMessage())


def _patch(record: Any) -> None:
    ctx = current()
    record["extra"].update(
        trace_id=ctx.trace_id,
        org_id=str(ctx.org_id) if ctx.org_id else None,
        project_id=str(ctx.project_id) if ctx.project_id else None,
        task_id=ctx.task_id or None,
        actor=ctx.actor,
    )
    record["message"] = redact(record["message"])


def setup_logging(service_name: str) -> None:
    """Configure loguru (JSON to stdout unless NEXUS_LOG_JSON=false), intercept stdlib logging. Idempotent."""
    global _configured
    from nexus_common.config import get_settings

    s = get_settings()
    logger.remove()
    logger.configure(extra={"service": service_name}, patcher=_patch)
    logger.add(sys.stdout, level=s.log_level, serialize=s.log_json, backtrace=False, diagnose=False)
    if not _configured:
        logging.basicConfig(handlers=[_Intercept()], level=0, force=True)
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "celery", "httpx", "langchain", "litellm"):
            lg = logging.getLogger(name)
            lg.handlers = [_Intercept()]
            lg.propagate = False
        _configured = True
