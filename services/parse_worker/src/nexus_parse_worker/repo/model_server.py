"""bge-m3 embeddings from model_server (contracts/internal.yaml#/embed, plan.md T15).

model_server runs on the host behind a circuit breaker named ``model_server``. When it is unavailable the
chunks are still written with ``embedding = NULL`` (BM25-only retrieval) and the task reports degradation
level 1 - a parse must never fail because embeddings could not be produced.
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from nexus_common import degrade
from nexus_common.http import client
from nexus_common.resilience import call_with_breaker

#: contracts/internal.yaml#/components/schemas/EmbedRequest allows at most 64 texts per call.
EMBED_BATCH_SIZE = 64
EMBEDDING_DIM = 1024
BREAKER_NAME = "model_server"


def embed_texts(texts: list[str]) -> list[list[float] | None]:
    """One vector per text, or all ``None`` when model_server is unavailable.

    The breaker (and the internal client) already turn 5xx/429/transport errors into ``TransientError``;
    any failure - including the breaker being open or Redis being unavailable - degrades this document to
    BM25-only retrieval instead of failing the task.
    """
    if not texts:
        return []
    vectors: list[list[float]] = []
    try:
        for start in range(0, len(texts), EMBED_BATCH_SIZE):
            batch = texts[start : start + EMBED_BATCH_SIZE]
            vectors.extend(call_with_breaker(BREAKER_NAME, _embed_batch, batch))
    except Exception as exc:  # embedding is best-effort; never fail the parse for it
        degrade.note(1, "model_server unavailable: chunks stored without embeddings")
        logger.warning("embedding skipped for {} chunks: {}", len(texts), type(exc).__name__)
        return [None] * len(texts)
    if len(vectors) != len(texts):  # pragma: no cover - defensive check on the remote contract
        degrade.note(1, "model_server returned a partial embedding batch")
        logger.warning("model_server returned {} vectors for {} texts", len(vectors), len(texts))
        return [None] * len(texts)
    return list(vectors)


def _embed_batch(texts: list[str]) -> list[list[float]]:
    with client(BREAKER_NAME) as http:
        response = http.post("/embed", json={"texts": texts})
        response.raise_for_status()
        payload: Any = response.json()
    vectors = payload.get("vectors") if isinstance(payload, dict) else None
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise ValueError("model_server /embed returned no usable vectors")
    checked: list[list[float]] = []
    for vector in vectors:
        if not isinstance(vector, list) or len(vector) != EMBEDDING_DIM:
            raise ValueError(f"model_server /embed returned a vector that is not {EMBEDDING_DIM}-dimensional")
        checked.append([float(value) for value in vector])
    return checked


__all__ = ["EMBEDDING_DIM", "embed_texts"]
