"""POST /embed. Contract: contracts/internal.yaml."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from nexus_model_server.backend import get_backend
from nexus_model_server.security import require_service_token

router = APIRouter(tags=["model"], dependencies=[Depends(require_service_token)])


class EmbedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    texts: list[Annotated[str, Field(min_length=1, max_length=20000)]] = Field(min_length=1, max_length=64)


class EmbedResult(BaseModel):
    model: Literal["bge-m3"] = "bge-m3"
    dim: Literal[1024] = 1024
    vectors: list[list[float]]


@router.post("/embed", response_model=EmbedResult)
def embed(request: EmbedRequest) -> EmbedResult:
    return EmbedResult(vectors=get_backend().embed(request.texts))
