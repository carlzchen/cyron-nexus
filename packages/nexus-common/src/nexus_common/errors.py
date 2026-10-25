"""Error model (architecture.md 4.4). Codes must match contracts/openapi.yaml#/components/schemas/ErrorCode."""

from __future__ import annotations

from typing import Any, Literal

ErrorCode = Literal[
    "UNAUTHORIZED",
    "TOKEN_EXPIRED",
    "FORBIDDEN",
    "VALIDATION_ERROR",
    "RATE_LIMITED",
    "PROJECT_NOT_FOUND",
    "PROJECT_EXISTS",
    "INVALID_PROJECT_STATE",
    "PIPELINE_RUNNING",
    "OPEN_FLAGS_REMAIN",
    "MEMBER_EXISTS",
    "USER_NOT_FOUND",
    "GROUP_NOT_FOUND",
    "DOCUMENT_NOT_FOUND",
    "PAGE_NOT_FOUND",
    "TASK_NOT_FOUND",
    "INVALID_TASK_STATE",
    "FLAG_NOT_FOUND",
    "CANDIDATE_NOT_FOUND",
    "EDGE_NOT_FOUND",
    "ENTITY_NOT_FOUND",
    "ISSUER_NOT_FOUND",
    "UPSTREAM_UNAVAILABLE",
    "LOCAL_MODEL_UNAVAILABLE",
    "LLM_OUTPUT_INVALID",
    "NOT_IMPLEMENTED",
    "INTERNAL_ERROR",
    "SELF_REVIEW_FORBIDDEN",
    "PENDING_CANDIDATES_REMAIN",
    "RULES_RERUNNING",
    "PROJECT_HAS_REVIEWS",
    "MEMBER_NOT_FOUND",
    "NO_ACTIVE_RUN",
    "RULE_RUN_NOT_FOUND",
]

DEFAULT_STATUS: dict[str, int] = {
    "UNAUTHORIZED": 401,
    "TOKEN_EXPIRED": 401,
    "FORBIDDEN": 403,
    "VALIDATION_ERROR": 422,
    "RATE_LIMITED": 429,
    "PROJECT_EXISTS": 409,
    "INVALID_PROJECT_STATE": 409,
    "PIPELINE_RUNNING": 409,
    "OPEN_FLAGS_REMAIN": 409,
    "MEMBER_EXISTS": 409,
    "INVALID_TASK_STATE": 409,
    "UPSTREAM_UNAVAILABLE": 502,
    "LOCAL_MODEL_UNAVAILABLE": 503,
    "LLM_OUTPUT_INVALID": 502,
    "NOT_IMPLEMENTED": 501,
    "INTERNAL_ERROR": 500,
    "SELF_REVIEW_FORBIDDEN": 409,
    "PENDING_CANDIDATES_REMAIN": 409,
    "RULES_RERUNNING": 409,
    "PROJECT_HAS_REVIEWS": 409,
    "NO_ACTIVE_RUN": 409,
}


class NexusError(Exception):
    """Raise anywhere; converted to application/problem+json by nexus_common.http."""

    def __init__(self, code: ErrorCode, detail: str = "", status: int | None = None, **extra: Any) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.status = status or DEFAULT_STATUS.get(code, 404 if code.endswith("_NOT_FOUND") else 400)
        self.extra = extra  # extra top-level problem members, e.g. existing_project_id


class TransientError(Exception):
    """Retryable failure (network, 5xx, 429, timeouts). Celery tasks retry only on this (contracts/tasks.yaml)."""
