"""POST /rerank. Contract: contracts/internal.yaml."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from nexus_model_server.backend import get_backend
from nexus_model_server.security import require_service_token

router = APIRouter(tags=["model"], dependencies=[Depends(require_service_token)])


class RerankRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: Annotated[str, Field(min_length=1, max_length=2000)]
    passages: list[Annotated[str, Field(min_length=1, max_length=8000)]] = Field(min_length=1, max_length=100)


class RerankResult(BaseModel):
    model: Literal["bge-reranker-v2-m3"] = "bge-reranker-v2-m3"
    scores: list[float]


@router.post("/rerank", response_model=RerankResult)
def rerank(request: RerankRequest) -> RerankResult:
    return RerankResult(scores=get_backend().rerank(request.query, request.passages))
