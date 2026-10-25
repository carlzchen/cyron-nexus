"""Model backends. Worker-owned (task model-server): FlagBackend loads ~/models/bge-m3 and
~/models/bge-reranker-v2-m3 on MPS (lazy import of FlagEmbedding, optional extra `models`);
FakeBackend returns deterministic vectors/scores for tests (NEXUS_MODEL_FAKE=true)."""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path
from typing import Any, Protocol

import numpy as np

DIM = 1024
EMBED_MODEL = "bge-m3"
RERANK_MODEL = "bge-reranker-v2-m3"
DEFAULT_EMBED_PATH = Path.home() / "models" / "bge-m3"
DEFAULT_RERANK_PATH = Path.home() / "models" / "bge-reranker-v2-m3"


class Backend(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...
    def rerank(self, query: str, passages: list[str]) -> list[float]: ...
    def is_ready(self) -> bool: ...


def fake_enabled() -> bool:
    """`NEXUS_MODEL_FAKE=true` selects the deterministic test backend."""
    return os.environ.get("NEXUS_MODEL_FAKE", "").strip().lower() in {"1", "true", "yes", "on"}


class FakeBackend:
    """Deterministic in-process backend used by tests and local demos without model weights."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    def rerank(self, query: str, passages: list[str]) -> list[float]:
        query_chars = set(query)
        if not query_chars:
            return [0.0 for _ in passages]
        return [len(query_chars & set(passage)) / len(query_chars) for passage in passages]

    def is_ready(self) -> bool:
        return True

    @staticmethod
    def _vector(text: str) -> list[float]:
        # sha256 is 32 bytes; repeating it 32 times gives exactly 1024 bytes.
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        raw = np.frombuffer(digest * (DIM // len(digest)), dtype=np.uint8).astype(np.float64)
        raw = (raw - 127.5) / 127.5
        norm = float(np.linalg.norm(raw))
        if norm == 0.0:  # pragma: no cover - impossible with real sha256 output, kept for safety
            vector = np.zeros(DIM, dtype=np.float64)
            vector[0] = 1.0
            return vector.tolist()
        return (raw / norm).tolist()


class FlagBackend:
    """Real BGE-M3 / bge-reranker-v2-m3 backend, loaded lazily on the first request.

    Until both models are loaded `is_ready()` is False, so `/readyz` reports 503.
    """

    def __init__(
        self,
        embed_path: Path | str = DEFAULT_EMBED_PATH,
        rerank_path: Path | str = DEFAULT_RERANK_PATH,
        *,
        devices: str = "mps",
        use_fp16: bool = True,
    ) -> None:
        self._embed_path = Path(embed_path)
        self._rerank_path = Path(rerank_path)
        self._devices = devices
        self._use_fp16 = use_fp16
        self._lock = threading.Lock()
        self._embedder: Any = None
        self._reranker: Any = None

    def is_ready(self) -> bool:
        return self._embedder is not None and self._reranker is not None

    def embed(self, texts: list[str]) -> list[list[float]]:
        embedder = self._load()["embedder"]
        result = embedder.encode(texts, return_dense=True)
        dense = result["dense_vecs"]
        return [[float(value) for value in row] for row in dense]

    def rerank(self, query: str, passages: list[str]) -> list[float]:
        reranker = self._load()["reranker"]
        scores = reranker.compute_score([[query, passage] for passage in passages], normalize=True)
        if isinstance(scores, (int, float)):
            scores = [scores]
        return [float(score) for score in scores]

    def _load(self) -> dict[str, Any]:
        if self.is_ready():
            return {"embedder": self._embedder, "reranker": self._reranker}
        with self._lock:
            if self._embedder is None or self._reranker is None:
                # Optional extra `models`: import only when the real backend is actually used.
                from FlagEmbedding import BGEM3FlagModel, FlagReranker

                embedder = BGEM3FlagModel(
                    str(self._embed_path), use_fp16=self._use_fp16, devices=self._devices
                )
                reranker = FlagReranker(
                    str(self._rerank_path), use_fp16=self._use_fp16, devices=self._devices
                )
                # Publish both models together: /readyz only turns green when both are usable.
                self._reranker = reranker
                self._embedder = embedder
        return {"embedder": self._embedder, "reranker": self._reranker}


_backend: Backend | None = None
_backend_fake: bool | None = None


def get_backend() -> Backend:
    """Return the process-wide backend, rebuilding it when the fake/real mode changes."""
    global _backend, _backend_fake
    use_fake = fake_enabled()
    if _backend is None or _backend_fake != use_fake:
        _backend = FakeBackend() if use_fake else FlagBackend()
        _backend_fake = use_fake
    return _backend


def is_ready() -> bool:
    return get_backend().is_ready()


def reset_backend() -> None:
    """Drop the cached backend (tests switch `NEXUS_MODEL_FAKE` without restarting the process)."""
    global _backend, _backend_fake
    _backend = None
    _backend_fake = None
