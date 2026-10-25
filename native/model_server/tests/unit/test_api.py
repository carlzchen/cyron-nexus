"""Unit tests for the local model server API (task T07)."""

from __future__ import annotations

import math
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from nexus_common.config import get_settings
from nexus_model_server import backend
from nexus_model_server.app import create_app

TOKEN = "test-service-token-0123456789abcdef"
AUTH = {"X-Nexus-Service-Token": TOKEN}


@pytest.fixture(autouse=True)
def fake_model(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("NEXUS_MODEL_FAKE", "true")
    monkeypatch.setenv("NEXUS_SERVICE_TOKEN", TOKEN)
    get_settings.cache_clear()
    backend.reset_backend()
    yield
    backend.reset_backend()
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


def _l2_norm(vector: list[float]) -> float:
    return math.sqrt(sum(value * value for value in vector))


def test_ac1_embed_returns_1024d_unit_vectors_for_three_texts(client: TestClient) -> None:
    response = client.post("/embed", json={"texts": ["甲方公司", "乙方公司", "丙方公司"]}, headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["model"] == "bge-m3"
    assert body["dim"] == 1024
    assert len(body["vectors"]) == 3
    for vector in body["vectors"]:
        assert len(vector) == 1024
        assert math.isclose(_l2_norm(vector), 1.0, rel_tol=0.0, abs_tol=1e-9)


def test_ac2_rerank_scores_match_passage_count(client: TestClient) -> None:
    response = client.post(
        "/rerank",
        json={"query": "关联方交易", "passages": ["关联方交易", "无关内容", "关联方"]},
        headers=AUTH,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["model"] == "bge-reranker-v2-m3"
    assert len(body["scores"]) == 3


def test_ac3_missing_service_token_is_unauthorized(client: TestClient) -> None:
    response = client.post("/embed", json={"texts": ["hello"]})

    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"


def test_ac3_wrong_service_token_is_unauthorized(client: TestClient) -> None:
    response = client.post(
        "/embed", json={"texts": ["hello"]}, headers={"X-Nexus-Service-Token": "wrong-token"}
    )

    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"


def test_ac4_readyz_is_503_before_models_are_loaded(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setenv("NEXUS_MODEL_FAKE", "false")
    backend.reset_backend()

    response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["checks"]["model"] is False


def test_readyz_is_200_with_fake_backend(client: TestClient) -> None:
    response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json()["checks"]["model"] is True


def test_more_than_64_texts_is_422(client: TestClient) -> None:
    response = client.post("/embed", json={"texts": ["文本"] * 65}, headers=AUTH)

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_same_text_embeds_identically_twice(client: TestClient) -> None:
    payload = {"texts": ["同一段文本"]}

    first = client.post("/embed", json=payload, headers=AUTH)
    second = client.post("/embed", json=payload, headers=AUTH)

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["vectors"] == second.json()["vectors"]


def test_rerank_is_deterministic(client: TestClient) -> None:
    payload = {"query": "关联方", "passages": ["关联方交易", "供应商"]}

    first = client.post("/rerank", json=payload, headers=AUTH)
    second = client.post("/rerank", json=payload, headers=AUTH)

    assert first.status_code == 200
    assert first.json()["scores"] == second.json()["scores"]
