"""flags, flags/{id}, flags/{id}/reviews. Contract: contracts/openapi.yaml."""

from fastapi import APIRouter

router = APIRouter(tags=["flags"])
