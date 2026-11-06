"""GET /internal/agent/quick: quick report for an A-share listed company (contracts/internal.yaml)."""

from __future__ import annotations

from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, Query

from nexus_agent.service import quick as quick_service
from nexus_common.auth import Principal, internal_principal
from nexus_common.errors import NexusError

router = APIRouter(tags=["agent"])


@router.get("/internal/agent/quick")
def quick_report(
    _principal: Annotated[Principal, Depends(internal_principal)],
    name: Annotated[str, Query(min_length=2, max_length=100)],
) -> dict[str, Any]:
    try:
        return quick_service.build(name)
    except httpx.HTTPError as exc:
        raise NexusError("UPSTREAM_UNAVAILABLE", "公开数据源暂时不可用，请稍后重试") from exc
