"""T90: Prometheus + Grafana observability overlay.

These are static, Docker-free checks of the compose overlay, the Prometheus scrape config and the provisioned
Grafana dashboards.  They are intentionally pure file/config assertions: starting the stack is out of scope for
unit tests (see AGENTS.md rule 7).
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
BASE_COMPOSE = COMPOSE_DIR / "docker-compose.yml"
OBSERVABILITY_COMPOSE = COMPOSE_DIR / "observability.compose.yml"
OBSERVABILITY_DIR = REPO_ROOT / "deploy" / "observability"
PROMETHEUS_CONFIG = OBSERVABILITY_DIR / "prometheus.yml"
GRAFANA_PROVISIONING = OBSERVABILITY_DIR / "grafana" / "provisioning"
DASHBOARDS_DIR = OBSERVABILITY_DIR / "grafana" / "dashboards"
METRICS_SOURCE = (
    REPO_ROOT / "packages" / "nexus-common" / "src" / "nexus_common" / "observability" / "metrics.py"
)

# The HTTP services of docker-compose.yml (uvicorn --port N + PORT=N).  Celery workers and the vite dev
# server have no metrics endpoint and must not be scraped.
EXPECTED_HTTP_SERVICES = {
    "gateway": 8000,
    "ingest": 8001,
    "registry": 8002,
    "graph": 8003,
    "rules": 8004,
    "agent": 8005,
}

# Fully pinned image references, e.g. prom/prometheus:v2.55.1 or grafana/grafana:11.4.0.
PINNED_IMAGE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+:v?\d+\.\d+\.\d+$")
REQUIRED_PASSWORD = re.compile(r"\$\{GRAFANA_ADMIN_PASSWORD:\?([^}]*)\}")
METRIC_DEFINITION = re.compile(r"(?:Counter|Gauge|Histogram)\(\s*\"([^\"]+)\"")
NEXUS_METRIC = re.compile(r"\bnexus_[A-Za-z0-9_]+\b")
# Series Prometheus derives from a defined histogram/counter.
DERIVED_SUFFIXES = ("_bucket", "_count", "_sum", "_created")


def _load_yaml(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _merge_compose(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Minimal docker-compose merge: mappings merge recursively, everything else is overridden."""
    merged = copy.deepcopy(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_compose(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _services_for_profile(merged: dict[str, Any], profile: str) -> set[str]:
    return {
        name for name, service in merged["services"].items() if profile in (service.get("profiles") or [])
    }


def _command_string(service: dict[str, Any]) -> str:
    command = service.get("command")
    if isinstance(command, list):
        return " ".join(str(part) for part in command)
    return str(command or "")


def _http_services(compose: dict[str, Any]) -> dict[str, int]:
    found: dict[str, int] = {}
    for name, service in compose["services"].items():
        match = re.search(r"\buvicorn\b.*?--port\s+(\d+)", _command_string(service))
        if match is None:
            continue
        port = int(match.group(1))
        assert (service.get("environment") or {}).get("PORT") == str(port), name
        found[name] = port
    return found


def _scrape_targets() -> dict[str, str]:
    config = _load_yaml(PROMETHEUS_CONFIG)
    targets: dict[str, str] = {}
    for job in config["scrape_configs"]:
        for static in job["static_configs"]:
            for target in static["targets"]:
                assert target not in targets, f"duplicate scrape target {target}"
                targets[target] = job["job_name"]
    return targets


def _expressions(node: Any) -> list[str]:
    if isinstance(node, dict):
        found = [value for key, value in node.items() if key == "expr" and isinstance(value, str)]
        for value in node.values():
            found.extend(_expressions(value))
        return found
    if isinstance(node, list):
        found = []
        for item in node:
            found.extend(_expressions(item))
        return found
    return []


def _defined_metrics() -> set[str]:
    return set(METRIC_DEFINITION.findall(METRICS_SOURCE.read_text(encoding="utf-8")))


def _resolve_metric(name: str, defined: set[str]) -> str | None:
    if name in defined:
        return name
    for suffix in DERIVED_SUFFIXES:
        if name.endswith(suffix) and name[: -len(suffix)] in defined:
            return name[: -len(suffix)]
    return None


# --------------------------------------------------------------------------- AC1
@pytest.mark.parametrize("service_name", ["prometheus", "grafana"])
def test_merged_config_runs_ops_services_only_in_ops_profile(service_name: str) -> None:
    base = _load_yaml(BASE_COMPOSE)
    overlay = _load_yaml(OBSERVABILITY_COMPOSE)
    merged = _merge_compose(base, overlay)

    assert service_name not in base["services"], "prometheus/grafana belong to the overlay, not the base file"
    service = merged["services"][service_name]
    assert service["profiles"] == ["ops"]
    assert service_name in _services_for_profile(merged, "ops")
    assert service_name not in _services_for_profile(merged, "core")
    assert service_name not in _services_for_profile(merged, "full")

    image = service["image"]
    assert PINNED_IMAGE.match(image), f"{service_name} image must be fully pinned, got {image!r}"
    assert ":latest" not in image
    assert service["mem_limit"] == "256m"
    assert service["networks"] == ["backend"]
    assert "backend" in merged["networks"], "the overlay relies on the base compose network"


def test_overlay_only_adds_prometheus_and_grafana() -> None:
    overlay = _load_yaml(OBSERVABILITY_COMPOSE)
    assert set(overlay["services"]) == {"prometheus", "grafana"}
    assert set(overlay.get("volumes") or {}) == {"prometheus-data", "grafana-data"}


# --------------------------------------------------------------------------- AC2
def test_prometheus_scrapes_every_http_service() -> None:
    expected = _http_services(_load_yaml(BASE_COMPOSE))
    assert expected == EXPECTED_HTTP_SERVICES

    targets = _scrape_targets()
    assert set(targets) == {f"{name}:{port}" for name, port in expected.items()}
    assert {targets[f"{name}:{port}"] for name, port in expected.items()} == set(expected)

    config = _load_yaml(PROMETHEUS_CONFIG)
    for job in config["scrape_configs"]:
        assert job["metrics_path"] == "/metrics"


def test_prometheus_does_not_scrape_workers_or_web() -> None:
    targets = set(_scrape_targets())
    hosts = {target.rsplit(":", 1)[0] for target in targets}
    assert "web" not in hosts
    assert not hosts & {
        "ingest-worker",
        "parse-worker",
        "extract-worker",
        "registry-worker",
        "graph-worker",
        "agent-run-worker",
        "agent-control-worker",
    }


# --------------------------------------------------------------------------- AC3
def test_dashboard_metric_names_are_defined_in_common_metrics() -> None:
    defined = _defined_metrics()
    assert defined == {
        "nexus_http_requests_total",
        "nexus_http_request_seconds",
        "nexus_breaker_state",
        "nexus_degrade_events_total",
        "nexus_provider_quota_remaining",
        "nexus_celery_task_seconds",
    }

    dashboards = sorted(DASHBOARDS_DIR.glob("*.json"))
    assert len(dashboards) == 2, "expected the service-overview and pipeline dashboards"

    unknown: list[str] = []
    for path in dashboards:
        exprs = _expressions(json.loads(path.read_text(encoding="utf-8")))
        assert exprs, f"{path.name} has no PromQL expressions"
        for expr in exprs:
            names = NEXUS_METRIC.findall(expr)
            assert names, f"{path.name}: expression without a nexus_* metric: {expr}"
            for name in names:
                if _resolve_metric(name, defined) is None:
                    unknown.append(f"{path.name}: {name} ({expr})")
    assert not unknown, "undefined metrics in dashboards: " + "; ".join(unknown)


def test_overview_dashboard_covers_service_signals() -> None:
    dashboard = json.loads((DASHBOARDS_DIR / "service-overview.json").read_text(encoding="utf-8"))
    joined = "\n".join(_expressions(dashboard))
    assert "nexus_http_requests_total" in joined
    assert "nexus_http_request_seconds_bucket" in joined
    assert 'status=~"5.."' in joined
    assert "nexus_breaker_state" in joined


def test_pipeline_dashboard_covers_task_counts_and_failures() -> None:
    dashboard = json.loads((DASHBOARDS_DIR / "pipeline.json").read_text(encoding="utf-8"))
    joined = "\n".join(_expressions(dashboard))
    assert "nexus_celery_task_seconds_count" in joined
    assert 'outcome="failure"' in joined


# --------------------------------------------------------------------------- edge case
def test_grafana_admin_password_is_required() -> None:
    raw = OBSERVABILITY_COMPOSE.read_text(encoding="utf-8")
    overlay = _load_yaml(OBSERVABILITY_COMPOSE)

    password = overlay["services"]["grafana"]["environment"]["GF_SECURITY_ADMIN_PASSWORD"]
    assert isinstance(password, str)
    match = REQUIRED_PASSWORD.fullmatch(password.strip())
    assert match is not None, "GRAFANA_ADMIN_PASSWORD must use the required ${VAR:?err} form"
    assert match.group(1)

    # An unset password must abort `docker compose config`, never fall back to a default credential.
    assert "${GRAFANA_ADMIN_PASSWORD:-" not in raw
    assert "${GRAFANA_ADMIN_PASSWORD}" not in raw
    assert "admin" != password.strip()


def test_grafana_provisioning_points_at_prometheus() -> None:
    datasource = _load_yaml(GRAFANA_PROVISIONING / "datasources" / "prometheus.yml")
    assert datasource["datasources"][0]["url"] == "http://prometheus:9090"

    providers = _load_yaml(GRAFANA_PROVISIONING / "dashboards" / "dashboards.yml")
    assert providers["providers"][0]["options"]["path"] == "/var/lib/grafana/dashboards"

    grafana = _load_yaml(OBSERVABILITY_COMPOSE)["services"]["grafana"]
    mounts = grafana["volumes"]
    assert any(mount.startswith("../observability/grafana/dashboards:") for mount in mounts), (
        "grafana must mount the dashboard directory"
    )
