"""GET /issuers/search. Contract: contracts/openapi.yaml (tags: issuers).

The exchange project list is owned by the ingest service; the gateway forwards the caller's
principal and merges every exchange declared by the contract when ``exchange`` is omitted. It does
not keep its own list of supported exchanges: an explicit exchange is passed through (including an
ingest 501/502), and the aggregate search marks exchanges whose ingest call fails as unavailable
while returning the remaining results.
"""

from __future__ import annotations

from typing import Annotated, Literal, cast, get_args

from fastapi import APIRouter, Depends, Query

from nexus_common.auth import Principal
from nexus_common.errors import NexusError
from nexus_contracts.generated.api import Exchange, IssuerCandidatePage, QuickReport
from nexus_gateway.clients import Internal
from nexus_gateway.deps import gateway_principal, rate_limited, validate_request_id

router = APIRouter(
    tags=["issuers"],
    dependencies=[Depends(validate_request_id), Depends(rate_limited())],
)

ExchangeName = Literal["sse", "szse", "bse", "hkex"]
#: Derived from contracts/openapi.yaml#/components/schemas/Exchange instead of a hand-written list.
ALL_EXCHANGES: tuple[ExchangeName, ...] = cast(
    tuple[ExchangeName, ...],
    get_args(Exchange.model_fields["root"].annotation),
)


@router.get(
    "/issuers/search",
    response_model=IssuerCandidatePage,
    operation_id="searchIssuers",
)
def search_issuers(
    current: Annotated[Principal, Depends(gateway_principal)],
    q: Annotated[str, Query(min_length=1, max_length=100)],
    exchange: Annotated[ExchangeName | None, Query()] = None,
    page: Annotated[int, Query()] = 1,
    size: Annotated[int, Query()] = 20,
) -> IssuerCandidatePage:
    # contracts/openapi.yaml: out-of-range pagination returns an empty page instead of a validation error.
    if page < 1 or size < 1 or size > 100:
        return IssuerCandidatePage(items=[], page=page, size=size, total=0)

    with Internal(current) as internal:
        if exchange is not None:
            # Forwarding is the only validation: ingest owns which exchanges it implements.
            return internal.ingest.search_issuers(Exchange(exchange), q, page, size)

        pages: list[IssuerCandidatePage] = []
        unavailable: list[Exchange] = []
        first_upstream_error: NexusError | None = None
        for exchange_name in ALL_EXCHANGES:
            try:
                pages.append(internal.ingest.search_issuers(Exchange(exchange_name), q, page, size))
            except NexusError as exc:
                # Degrade one exchange at a time: an upstream outage must not hide the others.
                if exc.code != "UPSTREAM_UNAVAILABLE" and exc.status != 502:
                    raise
                unavailable.append(Exchange(exchange_name))
                first_upstream_error = first_upstream_error or exc

        # Nothing could be merged: surface the upstream failure instead of an empty 200.
        if not pages and first_upstream_error is not None:
            raise first_upstream_error

    total = sum(item.total for item in pages)
    items = [candidate for item in pages for candidate in item.items]
    return IssuerCandidatePage(
        items=items,
        unavailable_exchanges=unavailable or None,
        page=page,
        size=size,
        total=total,
    )


__all__ = ["router"]


@router.get("/quick-report", response_model=QuickReport, operation_id="quickReport")
def quick_report(
    current: Annotated[Principal, Depends(gateway_principal)],
    q: Annotated[str, Query(min_length=2, max_length=100)],
) -> QuickReport:
    """Seconds-level report for an A-share listed company from public structured data (agent)."""
    with Internal(current) as internal:
        return internal.agent.quick_report(q.strip())
