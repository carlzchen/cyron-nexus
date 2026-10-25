"""Unit tests for nexus_common.auth (task T02)."""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from nexus_common.auth import (
    PRINCIPAL_HEADER,
    SERVICE_TOKEN_HEADER,
    Principal,
    decode_principal_header,
    encode_principal_header,
    internal_principal,
    make_dev_token,
    principal,
    set_principal_resolver,
    verify_token,
)
from nexus_common.config import get_settings
from nexus_common.errors import NexusError
from nexus_common.http import install_error_handlers

SECRET = "test-dev-jwt-secret-at-least-32-characters"
OTHER_SECRET = "another-dev-jwt-secret-at-least-32-chars"
SERVICE_TOKEN = "test-service-token-at-least-24-chars"
ORG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
USER_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


class FakeResolver:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def resolve(self, claims: dict) -> Principal:
        self.calls.append(claims)
        return Principal(
            user_id=USER_ID,
            org_id=ORG_ID,
            org_code=claims["org_code"],
            roles=frozenset(claims["realm_access"]["roles"]),
            group_codes=frozenset(claims["groups"]),
            actor=f"user:{USER_ID}",
        )


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_ENV", "test")
    monkeypatch.setenv("NEXUS_AUTH_MODE", "dev")
    monkeypatch.setenv("NEXUS_DEV_JWT_SECRET", SECRET)
    monkeypatch.setenv("NEXUS_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("NEXUS_JWT_AUDIENCE", "nexus")
    get_settings.cache_clear()
    set_principal_resolver(None)
    yield
    set_principal_resolver(None)
    get_settings.cache_clear()


def _app() -> TestClient:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/protected")
    def protected(p: Annotated[Principal, Depends(principal)]) -> dict[str, Any]:
        return {
            "user_id": str(p.user_id),
            "org_id": str(p.org_id),
            "org_code": p.org_code,
            "roles": sorted(p.roles),
            "groups": sorted(p.group_codes),
            "actor": p.actor,
        }

    @app.get("/internal")
    def internal(p: Annotated[Principal, Depends(internal_principal)]) -> dict[str, Any]:
        return {
            "user_id": str(p.user_id) if p.user_id else None,
            "org_id": str(p.org_id),
            "actor": p.actor,
        }

    return TestClient(app)


def _token(**overrides: Any) -> str:
    now = datetime.now(UTC)
    claims: dict[str, Any] = {
        "sub": "alice",
        "org_code": "broker-a",
        "realm_access": {"roles": ["analyst", "reviewer"]},
        "groups": ["g1", "g2"],
        "iat": now,
        "exp": now + timedelta(hours=1),
        "aud": "nexus",
    }
    claims.update(overrides)
    return jwt.encode(claims, SECRET, algorithm="HS256")


def _b64(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode("utf-8")).rstrip(b"=").decode("ascii")


@pytest.fixture
def resolver() -> FakeResolver:
    fake = FakeResolver()
    set_principal_resolver(fake)
    return fake


# --------------------------------------------------------------------- AC1
def test_verify_token_returns_contract_claims() -> None:
    token = make_dev_token(
        sub="alice", org_code="broker-a", roles=["analyst", "reviewer"], groups=["g1", "g2"]
    )

    claims = verify_token(token)

    assert claims["sub"] == "alice"
    assert claims["org_code"] == "broker-a"
    assert claims["realm_access"]["roles"] == ["analyst", "reviewer"]
    assert claims["groups"] == ["g1", "g2"]
    assert claims["aud"] == "nexus"
    assert claims["exp"] > claims["iat"]


def test_principal_route_resolves_claims(resolver: FakeResolver) -> None:
    token = make_dev_token(sub="alice", org_code="broker-a", roles=["analyst"], groups=["g1"])

    resp = _app().get("/protected", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["org_id"] == str(ORG_ID)
    assert body["org_code"] == "broker-a"
    assert body["roles"] == ["analyst"]
    assert body["groups"] == ["g1"]
    assert resolver.calls[0]["sub"] == "alice"


# --------------------------------------------------------------------- AC2
def test_expired_token_on_protected_route_is_401_token_expired(resolver: FakeResolver) -> None:
    token = make_dev_token(sub="alice", org_code="broker-a", roles=["analyst"], groups=[], ttl_s=-60)

    resp = _app().get("/protected", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401
    assert resp.json()["code"] == "TOKEN_EXPIRED"
    assert resolver.calls == []


# --------------------------------------------------------------------- AC3
def test_token_signed_with_another_key_is_401_unauthorized(
    resolver: FakeResolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = make_dev_token(sub="alice", org_code="broker-a", roles=["analyst"], groups=[])
    monkeypatch.setenv("NEXUS_DEV_JWT_SECRET", OTHER_SECRET)
    get_settings.cache_clear()

    resp = _app().get("/protected", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"
    assert resolver.calls == []


# --------------------------------------------------------------------- AC4
def test_principal_header_round_trip() -> None:
    p = Principal(
        user_id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        org_code="broker-a",
        roles=frozenset({"analyst", "reviewer"}),
        group_codes=frozenset({"g1", "g2"}),
        actor="user:abc",
    )

    encoded = encode_principal_header(p)

    assert "=" not in encoded
    assert set(encoded) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    assert decode_principal_header(encoded) == p


def test_principal_header_round_trip_for_system_actor() -> None:
    p = Principal(user_id=None, org_id=ORG_ID, org_code="", actor="svc:gateway")

    assert decode_principal_header(encode_principal_header(p)) == p


# --------------------------------------------------------------------- AC5
@pytest.mark.parametrize(
    "headers",
    [
        {PRINCIPAL_HEADER: _b64('{"org_id": "11111111-1111-1111-1111-111111111111"}')},
        {
            PRINCIPAL_HEADER: _b64('{"org_id": "11111111-1111-1111-1111-111111111111"}'),
            SERVICE_TOKEN_HEADER: "wrong-service-token",
        },
    ],
    ids=["missing", "wrong"],
)
def test_internal_route_rejects_missing_or_wrong_service_token(headers: dict[str, str]) -> None:
    resp = _app().get("/internal", headers=headers)

    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"


def test_internal_route_accepts_valid_service_token_and_principal() -> None:
    p = Principal(
        user_id=None,
        org_id=ORG_ID,
        org_code="broker-a",
        group_codes=frozenset({"g1"}),
        actor="svc:gateway",
    )

    resp = _app().get(
        "/internal",
        headers={
            SERVICE_TOKEN_HEADER: SERVICE_TOKEN,
            PRINCIPAL_HEADER: encode_principal_header(p),
        },
    )

    assert resp.status_code == 200
    assert resp.json() == {
        "user_id": None,
        "org_id": str(ORG_ID),
        "actor": "svc:gateway",
    }


def test_internal_route_requires_principal_header() -> None:
    resp = _app().get("/internal", headers={SERVICE_TOKEN_HEADER: SERVICE_TOKEN})

    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"


# ------------------------------------------------------------------ edge cases
@pytest.mark.parametrize(
    "authorization",
    [None, "", "Bearer", "Bearer   ", "Basic YWxpY2U6c2VjcmV0", "Token abc"],
    ids=["missing", "empty", "scheme-only", "blank-token", "basic", "token-scheme"],
)
def test_principal_rejects_missing_or_non_bearer_authorization(
    authorization: str | None, resolver: FakeResolver
) -> None:
    headers = {} if authorization is None else {"Authorization": authorization}

    resp = _app().get("/protected", headers=headers)

    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"
    assert resolver.calls == []


def test_token_with_other_audience_is_401(resolver: FakeResolver) -> None:
    token = _token(aud="another-service")

    resp = _app().get("/protected", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"
    assert resolver.calls == []


def test_token_without_required_claims_is_401(resolver: FakeResolver) -> None:
    for claim in ("sub", "org_code"):
        claims = {
            "sub": "alice",
            "org_code": "broker-a",
            "realm_access": {"roles": ["analyst"]},
            "groups": [],
            "exp": datetime.now(UTC) + timedelta(hours=1),
            "aud": "nexus",
        }
        claims.pop(claim)
        token = jwt.encode(claims, SECRET, algorithm="HS256")

        with pytest.raises(NexusError) as exc_info:
            verify_token(token)
        assert exc_info.value.code == "UNAUTHORIZED"


def test_unknown_role_is_ignored() -> None:
    token = make_dev_token(
        sub="alice",
        org_code="broker-a",
        roles=["analyst", "superuser", "root"],
        groups=[],
    )

    claims = verify_token(token)

    assert claims["realm_access"]["roles"] == ["analyst"]


def test_oidc_mode_raises_not_implemented(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_AUTH_MODE", "oidc")
    get_settings.cache_clear()

    with pytest.raises(NexusError) as exc_info:
        verify_token("anything")
    assert exc_info.value.code == "NOT_IMPLEMENTED"


@pytest.mark.parametrize(
    "value",
    [
        "not-base64!!",
        _b64("not json"),
        _b64("[]"),
        _b64('{"org_id": "not-a-uuid"}'),
        _b64('{"org_code": "broker-a"}'),
        _b64('{"org_id": "11111111-1111-1111-1111-111111111111", "roles": "analyst"}'),
    ],
    ids=["bad-base64", "bad-json", "not-object", "bad-uuid", "missing-org", "bad-roles"],
)
def test_internal_route_rejects_malformed_principal_header(value: str) -> None:
    resp = _app().get(
        "/internal",
        headers={SERVICE_TOKEN_HEADER: SERVICE_TOKEN, PRINCIPAL_HEADER: value},
    )

    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"
