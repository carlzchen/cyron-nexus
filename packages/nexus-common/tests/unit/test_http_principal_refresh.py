"""X-Nexus-Principal expires after 60 s: a bound callable is re-signed for every request."""

import httpx

from nexus_common.http import PRINCIPAL_HEADER, _make_request_hook, outbound_principal


def test_callable_principal_is_re_signed_per_request() -> None:
    minted = iter(["header-1", "header-2"])
    hook = _make_request_hook(True)
    seen = []
    with outbound_principal(lambda: next(minted)):
        for _ in range(2):
            request = httpx.Request("POST", "http://graph:8003/internal/graph/neighbors")
            hook(request)
            seen.append(request.headers[PRINCIPAL_HEADER])
    assert seen == ["header-1", "header-2"]


def test_fixed_principal_still_works() -> None:
    hook = _make_request_hook(True)
    request = httpx.Request("GET", "http://rules:8004/internal/x")
    with outbound_principal("fixed"):
        hook(request)
    assert request.headers[PRINCIPAL_HEADER] == "fixed"
