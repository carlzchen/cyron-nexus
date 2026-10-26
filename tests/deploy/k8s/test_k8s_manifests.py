"""Static checks for deploy/k8s: every compose core service is covered, secrets stay in Secret objects,
and every container has resources + the HTTP services have the compose health endpoints."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
K8S = ROOT / "deploy" / "k8s"
COMPOSE = ROOT / "deploy" / "compose" / "docker-compose.yml"
COMMON_ENV = K8S / "base" / "config" / "common.env"
OVERLAY = K8S / "overlays" / "docker-desktop"

INFRA = {"postgres", "redis", "rabbitmq", "minio", "neo4j"}
HTTP_SERVICES = {
    "gateway": 8000,
    "ingest": 8001,
    "registry": 8002,
    "graph": 8003,
    "rules": 8004,
    "agent": 8005,
    "web": 5173,
}
SECRET_NAME_RE = re.compile(r"(PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY|KMS_KEY|DATA_KEY|JWT)")
SECRET_LITERAL_RE = re.compile(
    r"(?i)\b(PG_SUPERUSER_PASSWORD|NEXUS_OWNER_DB_PASSWORD|NEXUS_APP_DB_PASSWORD|REDIS_PASSWORD|"
    r"RABBITMQ_PASSWORD|NEO4J_PASSWORD|MINIO_ROOT_PASSWORD|MINIO_KMS_KEY|NEXUS_DATA_KEY|"
    r"NEXUS_DEV_JWT_SECRET|NEXUS_SERVICE_TOKEN|NEXUS_DEEPSEEK_API_KEY|NEXUS_QCC_API_KEY)"
    r"\s*[:=]\s*[^\s$][^\s]*"
)


def load_documents() -> list[tuple[Path, dict[str, Any]]]:
    docs: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(K8S.rglob("*.yaml")):
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if doc is not None:
                docs.append((path, doc))
    return docs


def workloads() -> dict[str, tuple[str, dict[str, Any], Path]]:
    found: dict[str, tuple[str, dict[str, Any], Path]] = {}
    for path, doc in load_documents():
        kind = doc.get("kind")
        if kind not in {"Deployment", "StatefulSet", "Job"}:
            continue
        name = doc["metadata"]["name"]
        assert name not in found, f"{name} is declared twice: {found[name][2]} and {path}"
        found[name] = (kind, doc, path)
    return found


def compose_core_services() -> dict[str, dict[str, Any]]:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert compose["services"], "docker-compose.yml no longer declares services"
    core: dict[str, dict[str, Any]] = {}
    for name, spec in compose["services"].items():
        profiles = spec.get("profiles") or ["core"]
        if "core" in profiles:
            core[name] = spec
    return core


def pod_spec(doc: dict[str, Any]) -> dict[str, Any]:
    return doc["spec"]["template"]["spec"]


def main_container(doc: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [c for c in pod_spec(doc)["containers"] if c["name"] == name]
    assert len(matches) == 1, f"expected one container named {name}"
    return matches[0]


def all_containers(doc: dict[str, Any]) -> list[dict[str, Any]]:
    spec = pod_spec(doc)
    return [*spec.get("initContainers", []), *spec.get("containers", [])]


def memory_mi(quantity: str) -> int:
    match = re.fullmatch(r"(\d+)(Mi|Gi|m)?", str(quantity))
    assert match, f"unsupported memory quantity {quantity!r}"
    value = int(match.group(1))
    unit = match.group(2)
    if unit == "Gi":
        return value * 1024
    return value


def services() -> dict[str, dict[str, Any]]:
    return {doc["metadata"]["name"]: doc for _, doc in load_documents() if doc.get("kind") == "Service"}


# --------------------------------------------------------------------------- AC1


def test_every_core_compose_service_has_a_workload() -> None:
    """Edge case: dynamically read docker-compose.yml, so adding a core service without a manifest fails."""
    core = compose_core_services()
    declared = workloads()

    missing = sorted(set(core) - set(declared))
    assert not missing, f"compose core services without a Kubernetes workload: {missing}"
    assert set(declared) <= set(core), (
        f"workloads without a compose core service: {sorted(set(declared) - set(core))}"
    )

    for name in core:
        expected = "StatefulSet" if name in INFRA else "Job" if name == "migrate" else "Deployment"
        assert declared[name][0] == expected, f"{name} should be a {expected}, got {declared[name][0]}"


def test_infra_uses_statefulsets_with_pvc_and_services() -> None:
    declared = workloads()
    services_by_name = services()

    for name in INFRA:
        kind, doc, _ = declared[name]
        assert kind == "StatefulSet"
        assert doc["spec"]["serviceName"] == f"{name}-headless"
        claims = doc["spec"].get("volumeClaimTemplates") or []
        assert claims, f"{name} must declare a volumeClaimTemplate"
        assert all(
            claim.get("spec", {}).get("resources", {}).get("requests", {}).get("storage") for claim in claims
        )
        assert f"{name}-headless" in services_by_name
        assert services_by_name[f"{name}-headless"]["spec"]["clusterIP"] == "None"
        assert name in services_by_name, f"{name} needs a normal Service for compose-style DNS"


def test_compose_published_ports_have_services() -> None:
    core = compose_core_services()
    services_by_name = services()
    for name, spec in core.items():
        if not spec.get("ports"):
            continue
        assert name in services_by_name, f"{name} publishes a compose port but has no Service"
        assert services_by_name[name]["spec"]["ports"], f"{name} Service has no ports"


def test_migrate_is_a_one_shot_job() -> None:
    kind, doc, _ = workloads()["migrate"]
    assert kind == "Job"
    spec = pod_spec(doc)
    assert spec["restartPolicy"] == "Never"
    migrate = main_container(doc, "migrate")
    assert migrate["command"] == ["python", "-m", "nexus_common.bootstrap"]
    assert spec.get("initContainers"), "migrate should wait for postgres/neo4j/minio"
    assert "wait-for-infra" in {c["name"] for c in spec["initContainers"]}


def test_app_workloads_wait_for_migrate() -> None:
    for name, (kind, doc, _) in workloads().items():
        if kind != "Deployment" or name == "web":
            continue
        init = {c["name"]: c for c in pod_spec(doc).get("initContainers", [])}
        assert "wait-for-migrate" in init, f"{name} must wait for the migrate Job"
        command = "\n".join(str(part) for part in init["wait-for-migrate"]["command"])
        assert "to_regclass('public.orgs')" in command, f"{name} waits on the wrong migration marker"


# --------------------------------------------------------------------------- AC2


def iter_env_items(node: Any) -> Any:
    if isinstance(node, dict):
        if isinstance(node.get("name"), str) and "value" in node:
            yield node
        for value in node.values():
            yield from iter_env_items(value)
    elif isinstance(node, list):
        for value in node:
            yield from iter_env_items(value)


def test_no_secret_literals_in_manifests() -> None:
    raw = "\n".join(path.read_text(encoding="utf-8") for path in sorted(K8S.rglob("*.yaml")))
    match = SECRET_LITERAL_RE.search(raw)
    assert not match, f"secret-looking literal in deploy/k8s: {match.group(0)!r}"

    for path, doc in load_documents():
        for item in iter_env_items(doc):
            if SECRET_NAME_RE.search(item["name"]) and isinstance(item["value"], str):
                value = item["value"]
                assert "$(" in value, (
                    f"{path}: {item['name']} has a literal value instead of a Secret reference"
                )


def test_secrets_only_come_from_secret_generator() -> None:
    _, overlay = next((path, doc) for path, doc in load_documents() if path == OVERLAY / "kustomization.yaml")
    generators = overlay.get("secretGenerator") or []
    assert len(generators) == 1, "the overlay must declare exactly one secretGenerator"
    generator = generators[0]
    assert generator["name"] == "nexus-secrets"
    assert generator["envs"] == [".env"], "the secret generator must read the git-ignored .env"
    assert "literals" not in generator
    assert "files" not in generator

    for path, doc in load_documents():
        if doc.get("kind") == "Secret":
            assert "data" not in doc, f"{path} contains a literal Secret"
            assert "stringData" not in doc, f"{path} contains a literal Secret"
            raise AssertionError(f"{path} declares a Secret; use secretGenerator from .env")


def test_configmap_is_generated_from_non_secret_common_env() -> None:
    base = yaml.safe_load((K8S / "base" / "kustomization.yaml").read_text(encoding="utf-8"))
    generators = base.get("configMapGenerator") or []
    assert len(generators) == 1
    assert generators[0]["name"] == "nexus-common-env"
    assert generators[0]["envs"] == ["config/common.env"]
    assert generators[0]["options"]["disableNameSuffixHash"] is True

    values: dict[str, str] = {}
    for line in COMMON_ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        assert not SECRET_NAME_RE.search(key), f"{key} is secret and must not live in the ConfigMap"
        values[key] = value

    expected = {
        "NEXUS_ENV": "dev",
        "NEXUS_NEO4J_URI": "bolt://neo4j:7687",
        "NEXUS_MINIO_ENDPOINT": "minio:9000",
        "NEXUS_GATEWAY_URL": "http://gateway:8000",
        "NEXUS_INGEST_URL": "http://ingest:8001",
        "NEXUS_REGISTRY_URL": "http://registry:8002",
        "NEXUS_GRAPH_URL": "http://graph:8003",
        "NEXUS_RULES_URL": "http://rules:8004",
        "NEXUS_AGENT_URL": "http://agent:8005",
        "NEXUS_MODEL_SERVER_URL": "http://host.docker.internal:8100",
        "NEXUS_VLLM_URL": "http://host.docker.internal:8200/v1",
        "NEXUS_MINERU_URL": "http://host.docker.internal:8300",
    }
    assert set(expected) <= set(values), f"missing non-secret settings: {sorted(set(expected) - set(values))}"
    assert {key: values[key] for key in expected} == expected

    compose_common = ROOT / "deploy" / "compose" / "env" / "common.env"
    if compose_common.exists():
        assert (
            compose_common.read_text(encoding="utf-8").strip()
            == COMMON_ENV.read_text(encoding="utf-8").strip()
        )


def test_env_file_is_git_ignored() -> None:
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in ignored


# --------------------------------------------------------------------------- AC3


def test_every_container_has_memory_requests_and_limits() -> None:
    for name, (_, doc, path) in workloads().items():
        for container in all_containers(doc):
            resources = container.get("resources") or {}
            requests = resources.get("requests") or {}
            limits = resources.get("limits") or {}
            assert "memory" in requests, f"{path}: {name}/{container['name']} has no memory request"
            assert "memory" in limits, f"{path}: {name}/{container['name']} has no memory limit"
            assert memory_mi(requests["memory"]) <= memory_mi(limits["memory"])


def test_memory_limits_follow_compose_mem_limit() -> None:
    declared = workloads()
    for name, spec in compose_core_services().items():
        if "mem_limit" not in spec:
            continue
        _kind, doc, path = declared[name]
        container = main_container(doc, name)
        limit = container["resources"]["limits"]["memory"]
        assert memory_mi(limit) == memory_mi(spec["mem_limit"]), (
            f"{path}: {name} limit {limit} does not match compose mem_limit {spec['mem_limit']}"
        )


def test_http_services_have_readiness_and_liveness_probes() -> None:
    declared = workloads()
    for name, port in HTTP_SERVICES.items():
        _, doc, path = declared[name]
        container = main_container(doc, name)
        ports = {p["name"]: p["containerPort"] for p in container["ports"]}
        assert ports["http"] == port

        if name == "web":
            paths = ("/", "/")
        else:
            paths = ("/readyz", "/healthz")
        readiness, liveness = container["readinessProbe"], container["livenessProbe"]
        assert readiness["httpGet"] == {"path": paths[0], "port": "http"}, f"{path}: bad readiness probe"
        assert liveness["httpGet"] == {"path": paths[1], "port": "http"}, f"{path}: bad liveness probe"


def test_nexus_images_are_local_dev_images() -> None:
    core = compose_core_services()
    for name, (_, doc, path) in workloads().items():
        for container in all_containers(doc):
            image = container["image"]
            if not image.startswith("nexus/"):
                continue
            assert image.endswith(":dev"), f"{path}: {name} must use a nexus/<svc>:dev image"
            assert container["imagePullPolicy"] == "Never", f"{path}: {name} must never pull"
            if name != "web":
                assert image == core[name]["image"], (
                    f"{path}: {name} uses {image}, compose uses {core[name]['image']}"
                )
