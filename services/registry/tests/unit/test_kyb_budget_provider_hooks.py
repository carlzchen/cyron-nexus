"""Paid provider requests must reserve the KYB run budget before network I/O."""

from typing import Any

import pytest

from nexus_common.errors import TransientError
from nexus_registry import service as _registry_service  # noqa: F401
from nexus_registry.providers import qcc, tianyancha


@pytest.mark.parametrize("provider_module", [qcc, tianyancha])
def test_provider_stops_before_network_when_budget_denied(
    provider_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny() -> None:
        raise TransientError("budget unavailable")

    class NoNetwork:
        def post(self, *args: Any, **kwargs: Any) -> None:
            pytest.fail("budget-denied request must not reach the provider")

    monkeypatch.setattr(provider_module, "reserve_kyb_tool_call", deny)
    provider = (qcc.QccProvider if provider_module is qcc else tianyancha.TianyanchaProvider)(
        client=NoNetwork()
    )
    with pytest.raises(TransientError):
        provider._call_tool("tool", {}, [])
