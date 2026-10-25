"""Native model server app (port 8100). Planner-owned."""

from fastapi import FastAPI

from nexus_common.http import create_service_app
from nexus_model_server.routers import embed, rerank


def create_app() -> FastAPI:
    return create_service_app("model_server", routers=[(embed.router, ""), (rerank.router, "")])


app = create_app()
