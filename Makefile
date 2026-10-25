# Planner-owned. Worker gate = `make ci` (pipeline/pipe.py). Needs Docker for integration tests (testcontainers).
.PHONY: test lint ci ci-unit test-py test-web lint-py lint-web web-deps contracts env bootstrap migrate dev-token up down logs model-server

UV := uv run --all-packages --frozen
PY_DIRS := packages services native tests

web/node_modules/.package-lock.json: web/package-lock.json
	cd web && npm ci --silent --no-audit --no-fund

web-deps: web/node_modules/.package-lock.json

lint-py:
	$(UV) ruff check $(PY_DIRS) conftest.py
	$(UV) ruff format --check $(PY_DIRS) conftest.py
	$(UV) mypy $(PY_DIRS)

lint-web: web-deps
	cd web && npx eslint src && npx tsc -b --noEmit

lint: lint-py lint-web

test-py:
	$(UV) pytest $(PY_DIRS)

test-web: web-deps
	cd web && npx vitest run

test: test-py test-web

ci: lint test

ci-unit: lint
	$(UV) pytest $(PY_DIRS) -m "not integration"
	cd web && npx vitest run

# Regenerate contract types (planner only; outputs are committed).
contracts:
	$(UV) datamodel-codegen --input contracts/openapi.yaml --input-file-type openapi \
	  --output contracts/python/src/nexus_contracts/generated/api.py $(DMCG_OPTS)
	$(UV) datamodel-codegen --input contracts/internal.yaml --input-file-type openapi \
	  --output contracts/python/src/nexus_contracts/generated/internal.py $(DMCG_OPTS)
	npx --yes openapi-typescript@7 contracts/openapi.yaml -o contracts/ts/api.d.ts

DMCG_OPTS := --output-model-type pydantic_v2.BaseModel --target-python-version 3.12 --use-standard-collections \
  --use-union-operator --field-constraints --use-double-quotes --disable-timestamp --enum-field-as-literal all \
  --use-schema-description

COMPOSE := docker compose --env-file .env -f deploy/compose/docker-compose.yml
PROFILES ?= core
PROFILE_FLAGS := $(foreach p,$(PROFILES),--profile $(p))

# Generate a .env with random secrets (only if missing).
env:
	@test -f .env && echo ".env exists, not overwriting" || $(UV) python scripts/gen_env.py > .env

# One-shot bootstrap: roles, migrations, LangGraph schema, rule sets, Neo4j constraints, MinIO buckets.
bootstrap migrate:
	$(COMPOSE) --profile core run --rm migrate

# Usage: make dev-token ORG=broker-a ROLES=analyst,reviewer GROUPS=g1 SUB=alice
dev-token:
	@$(UV) python -c "from nexus_common.auth import make_dev_token as m; print(m(sub='$(or $(SUB),dev-user)', org_code='$(or $(ORG),dev-org)', roles='$(or $(ROLES),analyst,reviewer)'.split(','), groups='$(or $(GROUPS),g1)'.split(',')))"

# make up PROFILES="core ops"
up:
	$(COMPOSE) $(PROFILE_FLAGS) up -d --build

down:
	$(COMPOSE) --profile '*' down

logs:
	$(COMPOSE) logs -f --tail=100

model-server:
	uv run --frozen --package nexus-model-server --extra models uvicorn nexus_model_server.app:app --host 127.0.0.1 --port 8100
