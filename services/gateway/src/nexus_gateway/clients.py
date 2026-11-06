"""Typed clients for internal services (contracts/internal.yaml).

Worker-owned (task gateway-core). Each method forwards the caller's Principal via ``X-Nexus-Principal`` (through
the shared outbound client hook) and maps upstream ``application/problem+json`` responses 1:1 onto
:class:`nexus_common.errors.NexusError`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from nexus_common.auth import Principal, encode_principal_header
from nexus_common.errors import NexusError, TransientError
from nexus_common.http import client, outbound_principal
from nexus_contracts.generated.api import (
    Exchange,
    IssuerCandidate,
    IssuerCandidatePage,
    QuickReport,
    RunAccepted,
    Subgraph,
)
from nexus_contracts.generated.internal import (
    EdgeWithFacts,
    NeighborQuery,
    NeighborResult,
    PathQuery,
    PathQueryResult,
    RegistryLookupRequest,
    RegistryLookupResult,
    RuleRunRequest,
    RuleRunResult,
    RulesetSummary,
)

HttpFactory = Callable[[str], httpx.Client]

_PROBLEM_KEYS = {"type", "title", "status", "code", "detail", "trace_id"}
_FALLBACK_CODES = {
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMITED",
    502: "UPSTREAM_UNAVAILABLE",
}


def _root(value: Any) -> Any:
    """Unwrap a generated pydantic RootModel (Exchange, Role, ...) for query serialisation."""
    return value.root if hasattr(value, "root") else value


def _raise_upstream(response: httpx.Response) -> None:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    code = payload.get("code") or _FALLBACK_CODES.get(response.status_code, "INTERNAL_ERROR")
    detail = payload.get("detail") or payload.get("title") or f"upstream returned {response.status_code}"
    extra = {key: value for key, value in payload.items() if key not in _PROBLEM_KEYS}
    raise NexusError(code, str(detail), status=response.status_code, **extra)  # type: ignore[arg-type]


def _body(model: Any) -> dict[str, Any]:
    return model.model_dump(mode="json", exclude_none=True)


class _Group:
    def __init__(self, principal: Principal, factory: HttpFactory, service: str) -> None:
        self._principal = principal
        self._http = factory(service)
        self._service = service

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        try:
            with outbound_principal(encode_principal_header(self._principal)):
                response = self._http.request(method, path, params=params, json=json)
        except TransientError as exc:
            raise NexusError("UPSTREAM_UNAVAILABLE", f"{self._service} unavailable") from exc
        if response.status_code >= 400:
            _raise_upstream(response)
        return response.json()

    def close(self) -> None:
        self._http.close()


class IngestClient(_Group):
    """``ingest*`` operations in contracts/internal.yaml."""

    def __init__(self, principal: Principal, factory: HttpFactory) -> None:
        super().__init__(principal, factory, "ingest")

    def search_issuers(
        self, exchange: Exchange, q: str, page: int = 1, size: int = 20
    ) -> IssuerCandidatePage:
        payload = self._request(
            "GET",
            "/internal/ingest/issuers/search",
            params={"exchange": _root(exchange), "q": q, "page": page, "size": size},
        )
        return IssuerCandidatePage.model_validate(payload)

    def get_issuer(self, exchange: Exchange, external_ref: str) -> IssuerCandidate:
        payload = self._request(
            "GET",
            f"/internal/ingest/issuers/{_root(exchange)}/{external_ref}",
        )
        return IssuerCandidate.model_validate(payload)


class RegistryClient(_Group):
    """``registry*`` operations in contracts/internal.yaml."""

    def __init__(self, principal: Principal, factory: HttpFactory) -> None:
        super().__init__(principal, factory, "registry")

    def lookup(self, request: RegistryLookupRequest) -> RegistryLookupResult:
        payload = self._request("POST", "/internal/registry/lookup", json=_body(request))
        return RegistryLookupResult.model_validate(payload)


class GraphClient(_Group):
    """``graph*`` operations in contracts/internal.yaml."""

    def __init__(self, principal: Principal, factory: HttpFactory) -> None:
        super().__init__(principal, factory, "graph")

    def project_subgraph(self, project_id: uuid.UUID, depth: int = 3, include_weak: bool = True) -> Subgraph:
        payload = self._request(
            "GET",
            f"/internal/graph/projects/{project_id}/subgraph",
            params={"depth": depth, "include_weak": str(include_weak).lower()},
        )
        return Subgraph.model_validate(payload)

    def find_paths(self, request: PathQuery) -> PathQueryResult:
        payload = self._request("POST", "/internal/graph/paths", json=_body(request))
        return PathQueryResult.model_validate(payload)

    def neighbors(self, request: NeighborQuery) -> NeighborResult:
        payload = self._request("POST", "/internal/graph/neighbors", json=_body(request))
        return NeighborResult.model_validate(payload)

    def get_edge(self, project_id: uuid.UUID, edge_key: str) -> EdgeWithFacts:
        payload = self._request(
            "GET",
            f"/internal/graph/edges/{edge_key}",
            params={"project_id": str(project_id)},
        )
        return EdgeWithFacts.model_validate(payload)


class RulesClient(_Group):
    """``rules*`` operations in contracts/internal.yaml."""

    def __init__(self, principal: Principal, factory: HttpFactory) -> None:
        super().__init__(principal, factory, "rules")

    def list_rulesets(self) -> list[RulesetSummary]:
        payload = self._request("GET", "/internal/rules/rulesets")
        return [RulesetSummary.model_validate(item) for item in payload]

    def run(self, request: RuleRunRequest) -> RuleRunResult:
        payload = self._request("POST", "/internal/rules/runs", json=_body(request))
        return RuleRunResult.model_validate(payload)


class AgentClient(_Group):
    """``agent*`` operations in contracts/internal.yaml."""

    def __init__(self, principal: Principal, factory: HttpFactory) -> None:
        super().__init__(principal, factory, "agent")

    def start_run(self, project_id: uuid.UUID) -> RunAccepted:
        payload = self._request("POST", f"/internal/agent/projects/{project_id}/runs")
        return RunAccepted.model_validate(payload)

    def complete_review(self, project_id: uuid.UUID) -> RunAccepted:
        payload = self._request("POST", f"/internal/agent/projects/{project_id}/review:complete")
        return RunAccepted.model_validate(payload)

    def rerun_rules(self, project_id: uuid.UUID) -> RuleRunResult:
        payload = self._request("POST", f"/internal/agent/projects/{project_id}/rerun-rules")
        return RuleRunResult.model_validate(payload)

    def quick_report(self, name: str) -> QuickReport:
        return QuickReport.model_validate(
            self._request("GET", "/internal/agent/quick", params={"name": name})
        )


class Internal:
    """One typed client per internal service, all sharing the caller's Principal."""

    def __init__(
        self,
        principal: Principal,
        *,
        http_factory: HttpFactory | None = None,
        client_factory: HttpFactory | None = None,
    ) -> None:
        factory = http_factory or client_factory or client
        self.ingest = IngestClient(principal, factory)
        self.registry = RegistryClient(principal, factory)
        self.graph = GraphClient(principal, factory)
        self.rules = RulesClient(principal, factory)
        self.agent = AgentClient(principal, factory)

    def close(self) -> None:
        for group in (self.ingest, self.registry, self.graph, self.rules, self.agent):
            group.close()

    def __enter__(self) -> Internal:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


__all__ = [
    "AgentClient",
    "GraphClient",
    "IngestClient",
    "Internal",
    "RegistryClient",
    "RulesClient",
]
