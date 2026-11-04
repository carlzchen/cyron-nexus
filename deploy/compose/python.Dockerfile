# syntax=docker/dockerfile:1.7
# Shared image for all Python services. Build arg PACKAGE = workspace package (e.g. nexus-gateway).
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy PYTHONUNBUFFERED=1 UV_PROJECT_ENVIRONMENT=/app/.venv
ARG PACKAGE
# 1) dependencies only (cached unless manifests/lock change)
COPY pyproject.toml uv.lock ./
COPY contracts/python/pyproject.toml contracts/python/
COPY packages/nexus-common/pyproject.toml packages/nexus-common/
COPY services/gateway/pyproject.toml services/gateway/
COPY services/ingest/pyproject.toml services/ingest/
COPY services/parse_worker/pyproject.toml services/parse_worker/
COPY services/extract_worker/pyproject.toml services/extract_worker/
COPY services/registry/pyproject.toml services/registry/
COPY services/graph/pyproject.toml services/graph/
COPY services/rules/pyproject.toml services/rules/
COPY services/agent/pyproject.toml services/agent/
COPY services/vault/pyproject.toml services/vault/
COPY native/model_server/pyproject.toml native/model_server/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package ${PACKAGE}
# 2) source
COPY contracts ./contracts
COPY packages ./packages
COPY services ./services
COPY native ./native
COPY db ./db
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --package ${PACKAGE} \
 && useradd --create-home --uid 10001 nexus && mkdir -p /cache/hf /cache/screening && chown -R nexus /cache
USER nexus
ENV PATH="/app/.venv/bin:$PATH"
