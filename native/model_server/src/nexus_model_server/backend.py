"""Model backends. Worker-owned (task model-server): FlagBackend loads ~/models/bge-m3 and
~/models/bge-reranker-v2-m3 on MPS (lazy import of FlagEmbedding, optional extra `models`);
FakeBackend returns deterministic vectors/scores for tests (NEXUS_MODEL_FAKE=true)."""

from __future__ import annotations

from typing import Protocol


class Backend(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...
    def rerank(self, query: str, passages: list[str]) -> list[float]: ...


def get_backend() -> Backend:
    raise NotImplementedError("task model-server")
