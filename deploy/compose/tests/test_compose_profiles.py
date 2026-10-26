"""T33: compose auth/ops profiles (Keycloak, OPA, Nacos) and the core vault services.

Static assertions are the default; a few tests also ask `docker compose config` to resolve `include`,
profiles and `${...:?}` interpolation.  Compose config needs no daemon and no running containers, so these
remain unit tests (AGENTS.md rule 7).  To stay independent of the developer's untracked `deploy/compose/env`
helpers, every compose invocation runs on a throwaway copy with the non-secret env files materialised.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
BASE_COMPOSE = COMPOSE_DIR / "docker-compose.yml"
OBSERVABILITY_COMPOSE = COMPOSE_DIR / "observability.compose.yml"
VAULT_COMPOSE = COMPOSE_DIR / "keycloak" / "vault.compose.yml"
AUTH_ENV = COMPOSE_DIR / "env" / "auth.env"
OPS_ENV = COMPOSE_DIR / "env" / "ops.env"
REALM_JSON = COMPOSE_DIR / "keycloak" / "nexus-realm.json"
KEYCLOAK_README = COMPOSE_DIR / "keycloak" / "README.md"
NACOS_README = COMPOSE_DIR / "nacos" / "README.md"
GEN_ENV = REPO_ROOT / "scripts" / "gen_env.py"
DEGRADE_SOURCE = REPO_ROOT / "packages" / "nexus-common" / "src" / "nexus_common" / "degrade.py"
CLICKHOUSE_MEMORY = COMPOSE_DIR / "clickhouse" / "memory.xml"

REQUIRED_VAR = re.compile(r"\$\{([A-Z0-9_]+):\?")
MEM_LIMIT = re.compile(r"^(\d+)([mg])$")
THIRTEEN_GIB_MB = 13 * 1024

NEW_AUTH_SERVICES = {"keycloak", "opa"}
NEW_OPS_SERVICES = {"nacos"}
NEW_CORE_SERVICES = {"vault", "vault-worker"}
KEYCLOAK_ROLES = {"platform_admin", "org_admin", "analyst", "reviewer"}


def _load_yaml(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _all_declared_services() -> dict[str, dict[str, Any]]:
    """Services from the main file plus its include fragment (without invoking compose)."""
    services = dict(_load_yaml(BASE_COMPOSE)["services"])
    services.update(_load_yaml(VAULT_COMPOSE)["services"])
    return services


def _env_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        values[key] = value
    return values


def _required_vars() -> set[str]:
    """Every `${VAR:?...}` used by this task's compose files (the T90 overlay is owned elsewhere)."""
    text = "\n".join(path.read_text(encoding="utf-8") for path in (BASE_COMPOSE, VAULT_COMPOSE))
    return set(REQUIRED_VAR.findall(text))


def _gen_env_keys() -> set[str]:
    tree = ast.parse(GEN_ENV.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "vals" for target in node.targets
        ):
            assert isinstance(node.value, ast.Dict)
            return {key.value for key in node.value.keys if isinstance(key, ast.Constant)}
    raise AssertionError("scripts/gen_env.py no longer defines the `vals` dict")


def _materialise_compose_tree(tmp_path: Path) -> Path:
    """Copy the compose directory and fill the non-secret env files, if the checkout lacks them.

    `deploy/compose/env/common.env` and `langfuse.env` are tracked upstream but can be absent from a worktree
    created from an older commit; the tests must not depend on untracked developer state.
    """
    target = tmp_path / "compose"
    shutil.copytree(COMPOSE_DIR, target, dirs_exist_ok=True)
    env_dir = target / "env"
    env_dir.mkdir(parents=True, exist_ok=True)
    defaults = {
        "common.env": "NEXUS_ENV=dev\nNEXUS_GATEWAY_URL=http://gateway:8000\n",
        "langfuse.env": "CLICKHOUSE_URL=http://clickhouse:8123\n",
    }
    for name, content in defaults.items():
        path = env_dir / name
        if not path.exists():
            path.write_text(content, encoding="utf-8")
    return target


def _write_env(tmp_path: Path, *, drop: str | None = None) -> Path:
    variables = _required_vars() | {"GRAFANA_ADMIN_PASSWORD"}
    variables.discard(drop or "")
    path = tmp_path / "compose.env"
    path.write_text("\n".join(f"{name}=test-value" for name in sorted(variables)) + "\n", encoding="utf-8")
    return path


def _compose_config(
    tmp_path: Path,
    *profiles: str,
    with_observability: bool = False,
    drop: str | None = None,
) -> subprocess.CompletedProcess[str]:
    root = _materialise_compose_tree(tmp_path)
    env_file = _write_env(tmp_path, drop=drop)
    command = [
        "docker",
        "compose",
        "--env-file",
        str(env_file),
        "-f",
        str(root / "docker-compose.yml"),
    ]
    if with_observability:
        command += ["-f", str(root / "observability.compose.yml")]
    for profile in profiles:
        command += ["--profile", profile]
    command.append("config")
    return subprocess.run(command, cwd=root, capture_output=True, text=True, check=False)


def _configured_services(tmp_path: Path, *profiles: str, with_observability: bool = False) -> dict[str, Any]:
    result = _compose_config(tmp_path, *profiles, with_observability=with_observability)
    assert result.returncode == 0, result.stderr
    config = yaml.safe_load(result.stdout)
    assert isinstance(config.get("services"), dict)
    return config["services"]


def _mem_limit_mb(value: str) -> int:
    match = MEM_LIMIT.fullmatch(str(value))
    assert match, f"unsupported mem_limit {value!r}"
    amount = int(match.group(1))
    return amount // 1024 if match.group(2) == "g" else amount


def _command_string(service: dict[str, Any]) -> str:
    command = service.get("command")
    if isinstance(command, list):
        return " ".join(str(part) for part in command)
    return str(command or "")


def _client(realm: dict[str, Any], client_id: str) -> dict[str, Any]:
    matches = [client for client in realm["clients"] if client["clientId"] == client_id]
    assert len(matches) == 1, f"expected exactly one client {client_id}"
    return matches[0]


def _mapper_configs(client: dict[str, Any], mapper_type: str) -> list[dict[str, str]]:
    return [
        mapper.get("config", {})
        for mapper in client.get("protocolMappers", [])
        if mapper.get("protocolMapper") == mapper_type
    ]


def _user(realm: dict[str, Any], username: str) -> dict[str, Any]:
    matches = [user for user in realm["users"] if user["username"] == username]
    assert len(matches) == 1, f"expected exactly one user {username}"
    return matches[0]


# --------------------------------------------------------------------------- AC1: Keycloak realm + token claims
def test_keycloak_service_imports_the_nexus_realm() -> None:
    service = _load_yaml(BASE_COMPOSE)["services"]["keycloak"]
    assert re.fullmatch(r"quay\.io/keycloak/keycloak:26\.\d+\.\d+", service["image"]), service["image"]
    command = _command_string(service)
    assert "start-dev" in command
    assert "--import-realm" in command
    assert service["profiles"] == ["auth", "full"]
    assert service["ports"] == ["127.0.0.1:${NEXUS_KEYCLOAK_PORT:-8080}:8080"]
    mounts = service["volumes"]
    assert any("nexus-realm.json:/opt/keycloak/data/import/nexus-realm.json" in mount for mount in mounts)
    realm_path = Path(mounts[0].split(":", 1)[0].removeprefix("./"))
    assert (COMPOSE_DIR / realm_path).resolve() == REALM_JSON.resolve()


def test_realm_has_the_four_roles_and_two_orgs() -> None:
    realm = json.loads(REALM_JSON.read_text(encoding="utf-8"))
    assert realm["realm"] == "nexus"
    assert realm["enabled"] is True
    assert {role["name"] for role in realm["roles"]["realm"]} == KEYCLOAK_ROLES

    broker = _user(realm, "analyst-broker-a")
    bank = _user(realm, "admin-bank-b")
    assert broker["attributes"]["org_code"] == ["broker-a"]
    assert bank["attributes"]["org_code"] == ["bank-b"]
    assert "/broker-a/g1" in broker["groups"]
    assert "/bank-b/g2" in bank["groups"]
    assert {"analyst", "reviewer"} <= set(broker["realmRoles"])
    assert {"org_admin", "reviewer"} <= set(bank["realmRoles"])


def test_four_clients_pkce_gateway_and_claim_mappers() -> None:
    realm = json.loads(REALM_JSON.read_text(encoding="utf-8"))
    assert len(realm["clients"]) == 4
    assert {client["clientId"] for client in realm["clients"]} == {
        "nexus-web",
        "nexus-gateway",
        "nexus-cli",
        "nexus-internal",
    }

    web = _client(realm, "nexus-web")
    assert web["publicClient"] is True
    assert web["standardFlowEnabled"] is True
    assert web["attributes"]["pkce.code.challenge.method"] == "S256"

    gateway = _client(realm, "nexus-gateway")
    assert gateway["publicClient"] is False
    assert gateway["serviceAccountsEnabled"] is True

    for client_id in ("nexus-web", "nexus-cli"):
        client = _client(realm, client_id)
        org_mappers = _mapper_configs(client, "oidc-usermodel-attribute-mapper")
        assert any(
            mapper.get("user.attribute") == "org_code" and mapper.get("claim.name") == "org_code"
            for mapper in org_mappers
        ), client_id

        group_mappers = _mapper_configs(client, "oidc-group-membership-mapper")
        assert any(
            mapper.get("claim.name") == "groups" and mapper.get("full.path") == "false"
            for mapper in group_mappers
        ), client_id

        audience_mappers = _mapper_configs(client, "oidc-audience-mapper")
        assert any(mapper.get("included.custom.audience") == "nexus" for mapper in audience_mappers), (
            client_id
        )


def test_keycloak_readme_documents_the_manual_token_check() -> None:
    readme = KEYCLOAK_README.read_text(encoding="utf-8")
    assert "protocol/openid-connect/token" in readme
    assert "client_id=nexus-cli" in readme
    assert "analyst-broker-a" in readme
    for claim in ("org_code", "groups", "aud"):
        assert claim in readme
    assert "127.0.0.1:8080" in readme


# --------------------------------------------------------------------------- AC2: Nacos + T90 overlay
def test_nacos_is_standalone_and_loopback_only() -> None:
    service = _load_yaml(BASE_COMPOSE)["services"]["nacos"]
    assert re.fullmatch(r"nacos/nacos-server:v2\.4\.\d+", service["image"]), service["image"]
    assert service["profiles"] == ["ops", "full"]
    assert service["environment"]["MODE"] == "standalone"
    assert service["environment"]["NACOS_AUTH_ENABLE"] == "false"
    assert service["networks"] == ["backend"]
    assert service["mem_limit"]
    assert service["ports"] == ["127.0.0.1:${NEXUS_NACOS_PORT:-8848}:8848"]
    assert all(port.startswith("127.0.0.1:") for port in service["ports"])

    # Embedded Derby: no external database / config mount, so an empty first boot is valid.
    assert "volumes" in service
    assert service["volumes"] == ["nacos-data:/home/nacos/data"]
    assert not any(
        key.startswith(("MYSQL_", "POSTGRES_", "SPRING_DATASOURCE")) for key in service["environment"]
    )
    assert "depends_on" not in service


def test_nacos_and_t90_overlay_merge_with_distinct_names_and_shared_network(tmp_path: Path) -> None:
    services = _configured_services(tmp_path, "ops", with_observability=True)
    assert {"nacos", "prometheus", "grafana"} <= set(services)
    assert not ({"keycloak", "opa"} & set(services))
    for name in ("nacos", "prometheus", "grafana"):
        assert "backend" in services[name]["networks"], name

    # No duplicate service names: the overlay only adds Prometheus/Grafana.
    overlay = _load_yaml(OBSERVABILITY_COMPOSE)
    assert set(overlay["services"]) == {"prometheus", "grafana"}
    assert not (set(overlay["services"]) & set(_load_yaml(BASE_COMPOSE)["services"]))


def test_nacos_defaults_keep_degradation_at_l0() -> None:
    values = _env_values(OPS_ENV)
    assert values["NEXUS_NACOS_URL"] == "http://nacos:8848"
    assert values["NEXUS_NACOS_NAMESPACE"] == "public"

    # First boot has no published configuration; the application degradation level must default to 0.
    source = DEGRADE_SOURCE.read_text(encoding="utf-8")
    assert "default=0" in source
    assert "NEXUS_DEGRADE_LEVEL" not in values

    readme = NACOS_README.read_text(encoding="utf-8")
    assert "L0" in readme
    assert "127.0.0.1:8848" in readme


# --------------------------------------------------------------------------- AC3: profile isolation + budget
def test_profiles_isolated(tmp_path: Path) -> None:
    core = set(_configured_services(tmp_path, "core"))
    assert NEW_CORE_SERVICES <= core
    assert not (NEW_AUTH_SERVICES | NEW_OPS_SERVICES) & core

    core_auth = set(_configured_services(tmp_path, "core", "auth"))
    assert NEW_AUTH_SERVICES <= core_auth
    assert NEW_CORE_SERVICES <= core_auth
    assert not NEW_OPS_SERVICES & core_auth

    core_ops = set(_configured_services(tmp_path, "core", "ops"))
    assert NEW_OPS_SERVICES <= core_ops
    assert NEW_CORE_SERVICES <= core_ops
    assert not NEW_AUTH_SERVICES & core_ops


def test_vault_in_core_starts_after_migrate() -> None:
    services = _all_declared_services()
    for name in NEW_CORE_SERVICES:
        assert name in services
        assert services[name]["profiles"] == ["core", "full"]
        assert services[name]["image"] == "nexus/vault:dev"

    vault = services["vault"]
    assert vault["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert vault["environment"]["PORT"] == "8006"
    assert "uvicorn nexus_vault.app:app" in _command_string(vault)

    worker = services["vault-worker"]
    command = _command_string(worker)
    assert "-A nexus_vault.tasks" in command
    assert "-Q vault" in command
    assert "-c 1" in command
    assert worker["depends_on"]["migrate"]["condition"] == "service_completed_successfully"


def test_mem_budget() -> None:
    services = _all_declared_services()
    total = sum(
        _mem_limit_mb(service["mem_limit"]) for service in services.values() if "mem_limit" in service
    )
    assert total <= THIRTEEN_GIB_MB, f"compose memory budget {total} MiB exceeds 13 GiB"
    for name in NEW_AUTH_SERVICES | NEW_OPS_SERVICES | NEW_CORE_SERVICES:
        assert services[name].get("mem_limit"), f"{name} must declare a mem_limit"


def test_keycloak_and_nacos_use_small_heaps_and_clickhouse_is_untouched() -> None:
    services = _load_yaml(BASE_COMPOSE)["services"]
    keycloak = services["keycloak"]
    heap = re.search(r"-Xmx(\d+)m", keycloak["environment"]["JAVA_OPTS_APPEND"])
    assert heap is not None
    assert int(heap.group(1)) < _mem_limit_mb(keycloak["mem_limit"])

    nacos = services["nacos"]
    assert int(nacos["environment"]["JVM_XMX"].removesuffix("m")) < _mem_limit_mb(nacos["mem_limit"])

    # Edge case: keep ClickHouse's own memory.xml and its compose limit; squeeze the JVMs instead.
    assert services["clickhouse"]["mem_limit"] == "1536m"
    memory_xml = CLICKHOUSE_MEMORY.read_text(encoding="utf-8")
    assert "<max_server_memory_usage_to_ram_ratio>0.2</max_server_memory_usage_to_ram_ratio>" in memory_xml


def test_no_service_waits_for_keycloak() -> None:
    for name, service in _all_declared_services().items():
        depends_on = set(service.get("depends_on") or {})
        assert "keycloak" not in depends_on, f"{name} must not depend on the slow-starting Keycloak"


# --------------------------------------------------------------------------- AC4: required variables fail fast
def test_required_variables_are_generated_by_gen_env() -> None:
    required = _required_vars()
    assert required, "expected at least one ${VAR:?...} in the compose files"
    missing = required - _gen_env_keys()
    assert not missing, f"scripts/gen_env.py does not generate: {sorted(missing)}"


def test_compose_config_succeeds_with_generated_variables(tmp_path: Path) -> None:
    services = _configured_services(tmp_path, "core", "auth", "ops", with_observability=True)
    assert {"keycloak", "opa", "nacos", "vault", "vault-worker", "prometheus", "grafana"} <= set(services)


def test_missing_required_variable_fails_fast(tmp_path: Path) -> None:
    result = _compose_config(tmp_path, "core", drop="NEXUS_APP_DB_PASSWORD")
    assert result.returncode != 0
    assert "NEXUS_APP_DB_PASSWORD" in result.stderr


def test_no_hardcoded_admin_or_client_secrets() -> None:
    compose_text = BASE_COMPOSE.read_text(encoding="utf-8")
    assert "KC_BOOTSTRAP_ADMIN_PASSWORD: ${NEXUS_DEV_JWT_SECRET:?set in .env}" in compose_text
    assert "KC_BOOTSTRAP_ADMIN_PASSWORD: admin" not in compose_text

    realm = json.loads(REALM_JSON.read_text(encoding="utf-8"))
    for client in realm["clients"]:
        assert "secret" not in client, f"{client['clientId']} must not embed a client secret"

    for env_file in (AUTH_ENV, OPS_ENV):
        for key in _env_values(env_file):
            assert "PASSWORD" not in key, f"{env_file.name} contains secret {key}"
            assert "SECRET" not in key, f"{env_file.name} contains secret {key}"


@pytest.mark.parametrize("service_name", sorted(NEW_AUTH_SERVICES | NEW_OPS_SERVICES | NEW_CORE_SERVICES))
def test_new_services_have_logging_and_restart_policy(service_name: str) -> None:
    service = _all_declared_services()[service_name]
    assert service["logging"]["driver"] == "json-file"
    assert service["restart"] == "unless-stopped"
