"""rules FastAPI app. Planner-owned: register routers here only (already done for M1)."""

from fastapi import FastAPI

from nexus_common.health import standard_checks
from nexus_common.http import create_service_app
from nexus_rules.routers import rulesets, runs, ubo


def create_app() -> FastAPI:
    return create_service_app(
        "rules",
        readiness_checks=standard_checks(),
        routers=[(rulesets.router, ""), (runs.router, ""), (ubo.router, "")],
    )


app = create_app()
