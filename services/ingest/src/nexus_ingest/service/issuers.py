"""Issuer search / detail use-cases (contracts/internal.yaml#/internal/ingest)."""

from __future__ import annotations

from nexus_contracts.generated.internal import IssuerCandidate, IssuerCandidatePage
from nexus_ingest.adapters import Collector, get_collector


def search_issuers(
    exchange: str, q: str, page: int, size: int, *, collector: Collector | None = None
) -> IssuerCandidatePage:
    return (collector or get_collector(exchange)).search(q, page, size)


def get_issuer(exchange: str, external_ref: str, *, collector: Collector | None = None) -> IssuerCandidate:
    return (collector or get_collector(exchange)).get_issuer(external_ref)
