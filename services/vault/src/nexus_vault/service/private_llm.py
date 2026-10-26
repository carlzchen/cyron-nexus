"""Private-document LLM routing guard (US-23 AC3).

``nexus_common.llm`` already refuses to route private data to a cloud model. This module adds the
*early* check ``vault.import_document`` needs: before queueing ``extract.extract_private_document``
(the extract worker may be busy for minutes), vault asks the local model one trivial question. If
the local route is down the import fails immediately with ``LOCAL_MODEL_UNAVAILABLE`` and the upload
batch is marked failed -- without ever contacting DeepSeek.
"""

from __future__ import annotations

import uuid
from typing import Any

from nexus_common.errors import NexusError, TransientError
from nexus_common.llm import complete_json

PROBE_VERSION = "vault-local-probe.v1"

_PROBE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["ready"],
    "properties": {"ready": {"type": "boolean"}},
}
_PROBE_MESSAGES = [
    {
        "role": "user",
        "content": 'Return exactly {"ready": true}. This is a local model availability probe; it carries no document content.',
    }
]


def ensure_local_model_available(*, org_id: uuid.UUID, document_id: uuid.UUID) -> None:
    """Raise ``LOCAL_MODEL_UNAVAILABLE`` unless the private (local) route answers.

    ``TransientError`` (5xx/timeout from the local server) is allowed to propagate so the Celery task
    retries instead of failing the batch.
    """
    try:
        complete_json(
            "map_columns",
            _PROBE_MESSAGES,
            _PROBE_SCHEMA,
            source_document_ids=[document_id],
            org_id=org_id,
            prompt_version=PROBE_VERSION,
        )
    except TransientError:
        raise
    except NexusError as exc:
        if exc.code == "LOCAL_MODEL_UNAVAILABLE":
            raise
        raise NexusError(
            "LOCAL_MODEL_UNAVAILABLE", f"private document model probe failed: {exc.detail}"
        ) from exc


__all__ = ["PROBE_VERSION", "ensure_local_model_available"]
