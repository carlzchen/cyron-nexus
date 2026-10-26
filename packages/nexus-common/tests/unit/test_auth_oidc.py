"""Unit tests for Keycloak OIDC verification and short-lived principal headers (task T32)."""

from __future__ import annotations

import base64
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import httpx
import jwt
import pytest
import respx
import time_machine
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from nexus_common.auth import (
    JWKS_CACHE_TTL_S,
    PRINCIPAL_HEADER,
    SERVICE_TOKEN_HEADER,
    Principal,
    clear_jwks_cache,
    decode_principal_header,
    encode_principal_header,
    internal_principal,
    jwks_url,
    principal,
    set_principal_resolver,
    verify_oidc_token,
    verify_token,
)
from nexus_common.config import get_settings
from nexus_common.errors import NexusError
from nexus_common.http import install_error_handlers

ISSUER = "https://keycloak.test/realms/nexus"
JWKS_URL = f"{ISSUER}/protocol/openid-connect/certs"
KID = "nexus-test-key"
SERVICE_TOKEN = "test-service-token-at-least-24-chars"
ORG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
USER_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")

# One RSA key for the whole module: generating 2048-bit keys is slow and the key never changes.
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC_JWK: dict[str, Any] = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(PRIVATE_KEY.public_key()))
PUBLIC_JWK.update({"kid": KID, "use": "sig", "alg": "RS256"})
JWKS_DOCUMENT = {"keys": [PUBLIC_JWK]}


class FakeResolver:
    """Stand-in for the DB resolver: records normalised claims and returns a fixed Principal."""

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
def _settings(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("NEXUS_ENV", "test")
    monkeypatch.setenv("NEXUS_AUTH_MODE", "oidc")
    monkeypatch.setenv("NEXUS_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("NEXUS_OIDC_JWKS_URL", JWKS_URL)
    monkeypatch.setenv("NEXUS_JWT_AUDIENCE", "nexus")
    monkeypatch.setenv("NEXUS_SERVICE_TOKEN", SERVICE_TOKEN)
    get_settings.cache_clear()
    clear_jwks_cache()
    set_principal_resolver(None)
    yield
    set_principal_resolver(None)
    clear_jwks_cache()
    get_settings.cache_clear()


@pytest.fixture
def resolver() -> FakeResolver:
    fake = FakeResolver()
    set_principal_resolver(fake)
    return fake


def _app() -> TestClient:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/protected")
    def protected(p: Annotated[Principal, Depends(principal)]) -> dict[str, Any]:
        return {"org_code": p.org_code, "org_id": str(p.org_id), "roles": sorted(p.roles)}

    @app.get("/internal")
    def internal(p: Annotated[Principal, Depends(internal_principal)]) -> dict[str, Any]:
        return {"org_code": p.org_code, "org_id": str(p.org_id)}

    return TestClient(app)


def _token(**overrides: Any) -> str:
    now = datetime.now(UTC)
    claims: dict[str, Any] = {
        "sub": "alice",
        "org_code": "broker-a",
        "realm_access": {"roles": ["analyst", "reviewer"]},
        "groups": ["g1"],
        "iat": now,
        "exp": now + timedelta(hours=1),
        "aud": "nexus",
        "iss": ISSUER,
    }
    claims.update(overrides)
    return jwt.encode(claims, PRIVATE_KEY, algorithm="RS256", headers={"kid": KID})


def _mock_jwks(response: httpx.Response | None = None) -> Any:
    return respx.get(JWKS_URL).mock(
        return_value=response if response is not None else httpx.Response(200, json=JWKS_DOCUMENT)
    )


def _b64(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode("utf-8")).rstrip(b"=").decode("ascii")


def _header_payload(encoded: str) -> dict[str, Any]:
    padded = encoded + "=" * (-len(encoded) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


# --------------------------------------------------------------------- AC1
@respx.mock
def test_valid_token_principal(resolver: FakeResolver) -> None:
    _mock_jwks()

    resp = _app().get("/protected", headers={"Authorization": f"Bearer {_token()}"})

    assert resp.status_code == 200
    assert resp.json()["org_code"] == "broker-a"
    assert resp.json()["org_id"] == str(ORG_ID)
    assert resp.json()["roles"] == ["analyst", "reviewer"]
    assert resolver.calls[0]["sub"] == "alice"


@respx.mock
def test_aud_mismatch_unauthorized(resolver: FakeResolver) -> None:
    _mock_jwks()

    resp = _app().get("/protected", headers={"Authorization": f"Bearer {_token(aud='another-service')}"})

    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"
    assert resolver.calls == []


@respx.mock
def test_issuer_mismatch_unauthorized(resolver: FakeResolver) -> None:
    _mock_jwks()

    resp = _app().get(
        "/protected",
        headers={"Authorization": f"Bearer {_token(iss='https://evil.test/realms/nexus')}"},
    )

    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"
    assert resolver.calls == []


@respx.mock
def test_expired_token_code(resolver: FakeResolver) -> None:
    _mock_jwks()
    expired = _token(exp=datetime.now(UTC) - timedelta(seconds=5))

    resp = _app().get("/protected", headers={"Authorization": f"Bearer {expired}"})

    assert resp.status_code == 401
    assert resp.json()["code"] == "TOKEN_EXPIRED"
    assert resolver.calls == []


@respx.mock
def test_token_without_exp_is_unauthorized() -> None:
    _mock_jwks()
    now = datetime.now(UTC)
    claims = {
        "sub": "alice",
        "org_code": "broker-a",
        "realm_access": {"roles": ["analyst"]},
        "groups": [],
        "iat": now,
        "aud": "nexus",
        "iss": ISSUER,
    }
    token = jwt.encode(claims, PRIVATE_KEY, algorithm="RS256", headers={"kid": KID})

    with pytest.raises(NexusError) as exc_info:
        verify_token(token)

    assert exc_info.value.code == "UNAUTHORIZED"


@respx.mock
@pytest.mark.parametrize("claim", ["sub", "org_code"])
def test_missing_identity_claim_is_unauthorized(claim: str) -> None:
    _mock_jwks()
    now = datetime.now(UTC)
    claims: dict[str, Any] = {
        "sub": "alice",
        "org_code": "broker-a",
        "realm_access": {"roles": ["analyst"]},
        "groups": [],
        "exp": now + timedelta(hours=1),
        "aud": "nexus",
        "iss": ISSUER,
    }
    claims.pop(claim)
    token = jwt.encode(claims, PRIVATE_KEY, algorithm="RS256", headers={"kid": KID})

    with pytest.raises(NexusError) as exc_info:
        verify_token(token)

    assert exc_info.value.code == "UNAUTHORIZED"


@respx.mock
def test_not_before_in_the_future_is_unauthorized() -> None:
    _mock_jwks()
    now = datetime.now(UTC)
    token = _token(nbf=now + timedelta(minutes=5))

    with pytest.raises(NexusError) as exc_info:
        verify_token(token)

    assert exc_info.value.code == "UNAUTHORIZED"


@respx.mock
def test_hs256_token_rejected_in_oidc_mode() -> None:
    _mock_jwks()
    token = jwt.encode(
        {"sub": "alice", "org_code": "broker-a", "exp": datetime.now(UTC) + timedelta(hours=1)},
        "symmetric-secret-at-least-32-characters",
        algorithm="HS256",
    )

    with pytest.raises(NexusError) as exc_info:
        verify_token(token)

    assert exc_info.value.code == "UNAUTHORIZED"


# ------------------------------------------------------- JWKS caching (edge cases)
@respx.mock
def test_jwks_cache_survives_fetch_error(resolver: FakeResolver) -> None:
    route = _mock_jwks()
    token = _token()

    assert verify_oidc_token(token)["org_code"] == "broker-a"
    assert route.call_count == 1
    # Within five minutes the cached keys are used without another fetch.
    assert verify_oidc_token(token)["org_code"] == "broker-a"
    assert route.call_count == 1

    # Cache expired and Keycloak is down: keep using the last good keys.
    route.mock(return_value=httpx.Response(503))
    with time_machine.travel(datetime.now(UTC) + timedelta(seconds=JWKS_CACHE_TTL_S + 1), tick=False):
        assert verify_oidc_token(token)["org_code"] == "broker-a"
    assert route.call_count == 2


@respx.mock
def test_jwks_fetch_failure_with_empty_cache_is_unauthorized(resolver: FakeResolver) -> None:
    _mock_jwks(httpx.Response(503))

    resp = _app().get("/protected", headers={"Authorization": f"Bearer {_token()}"})

    # JWKS outage is an auth failure (401), never an internal error / 500.
    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"
    assert resolver.calls == []


@respx.mock
def test_unknown_kid_is_unauthorized() -> None:
    _mock_jwks()
    token = jwt.encode(
        {
            "sub": "alice",
            "org_code": "broker-a",
            "realm_access": {"roles": ["analyst"]},
            "groups": [],
            "exp": datetime.now(UTC) + timedelta(hours=1),
            "aud": "nexus",
            "iss": ISSUER,
        },
        PRIVATE_KEY,
        algorithm="RS256",
        headers={"kid": "rotated-away"},
    )

    with pytest.raises(NexusError) as exc_info:
        verify_token(token)

    assert exc_info.value.code == "UNAUTHORIZED"


@respx.mock
def test_jwks_url_is_derived_from_issuer_when_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NEXUS_OIDC_JWKS_URL", "")
    get_settings.cache_clear()
    assert jwks_url() == JWKS_URL
    respx.get(JWKS_URL).mock(return_value=httpx.Response(200, json=JWKS_DOCUMENT))

    assert verify_token(_token())["org_code"] == "broker-a"


def test_oidc_without_configuration_keeps_not_implemented(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_OIDC_ISSUER", "")
    monkeypatch.setenv("NEXUS_OIDC_JWKS_URL", "")
    get_settings.cache_clear()

    with pytest.raises(NexusError) as exc_info:
        verify_token("anything")

    assert exc_info.value.code == "NOT_IMPLEMENTED"


# --------------------------------------- service-to-service principal header (exp)
def test_principal_header_has_short_exp_and_round_trips() -> None:
    p = Principal(user_id=USER_ID, org_id=ORG_ID, org_code="broker-a", actor="user:alice")

    encoded = encode_principal_header(p)
    payload = _header_payload(encoded)

    assert 0 < payload["exp"] - time.time() <= 60
    assert decode_principal_header(encoded) == p


def test_expired_principal_header_is_unauthorized() -> None:
    encoded = encode_principal_header(
        Principal(user_id=None, org_id=ORG_ID, org_code="broker-a", actor="svc:gateway")
    )

    with time_machine.travel(datetime.now(UTC) + timedelta(seconds=61), tick=False):
        with pytest.raises(NexusError) as exc_info:
            decode_principal_header(encoded)

    assert exc_info.value.code == "UNAUTHORIZED"


def test_principal_header_without_exp_is_unauthorized() -> None:
    value = _b64('{"org_id": "11111111-1111-1111-1111-111111111111", "actor": "svc:gateway"}')

    with pytest.raises(NexusError) as exc_info:
        decode_principal_header(value)

    assert exc_info.value.code == "UNAUTHORIZED"


def test_principal_header_with_long_lifetime_is_unauthorized() -> None:
    encoded = encode_principal_header(
        Principal(user_id=None, org_id=ORG_ID, org_code="broker-a", actor="svc:gateway"),
        exp_seconds=3600,
    )

    with pytest.raises(NexusError) as exc_info:
        decode_principal_header(encoded)

    assert exc_info.value.code == "UNAUTHORIZED"


def test_internal_route_rejects_expired_principal_header() -> None:
    encoded = encode_principal_header(
        Principal(user_id=None, org_id=ORG_ID, org_code="broker-a", actor="svc:gateway")
    )

    with time_machine.travel(datetime.now(UTC) + timedelta(seconds=61), tick=False):
        resp = _app().get(
            "/internal",
            headers={SERVICE_TOKEN_HEADER: SERVICE_TOKEN, PRINCIPAL_HEADER: encoded},
        )

    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"
