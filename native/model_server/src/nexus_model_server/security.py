"""Service-token authentication for the local model server (contracts/internal.yaml)."""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import Header

from nexus_common.auth import SERVICE_TOKEN_HEADER
from nexus_common.config import get_settings
from nexus_common.errors import NexusError


def require_service_token(
    token: Annotated[str | None, Header(alias=SERVICE_TOKEN_HEADER)] = None,
) -> None:
    """Require the shared service token; missing, wrong or unconfigured -> 401 UNAUTHORIZED."""
    expected = get_settings().service_token.get_secret_value()
    if not expected or token is None or not hmac.compare_digest(token.encode(), expected.encode()):
        raise NexusError("UNAUTHORIZED", "invalid service token")
