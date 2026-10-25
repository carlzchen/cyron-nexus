# Shared image for all Python services. Build arg PACKAGE = workspace package (e.g. nexus-gateway).
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock ./
COPY contracts ./contracts
COPY packages ./packages
COPY services ./services
COPY native ./native
COPY db ./db
ARG PACKAGE
RUN uv sync --frozen --no-dev --package ${PACKAGE}
ENV PATH="/app/.venv/bin:$PATH"
