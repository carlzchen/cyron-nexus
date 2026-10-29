"""Resolution cache keys follow facts' input content, not backfilled entity IDs."""

import uuid
from types import SimpleNamespace

from nexus_extract_worker.repo.resolution import facts_digest


def test_digest_tracks_payload_and_kind_but_not_resolution_output() -> None:
    fact = SimpleNamespace(
        id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        kind="shareholder",
        payload={"name": "甲", "ratio": "0.3"},
        subject_entity_id=None,
        object_entity_id=None,
    )
    baseline = facts_digest([fact])
    fact.subject_entity_id = uuid.uuid4()
    assert facts_digest([fact]) == baseline
    fact.payload = {"ratio": "0.3", "name": "甲"}
    assert facts_digest([fact]) == baseline
    fact.payload = {"name": "乙", "ratio": "0.3"}
    assert facts_digest([fact]) != baseline
    fact.payload = {"name": "甲", "ratio": "0.3"}
    fact.kind = "officer"
    assert facts_digest([fact]) != baseline


def test_digest_is_order_independent() -> None:
    facts = [
        SimpleNamespace(id=uuid.uuid4(), document_id=uuid.uuid4(), kind="alias", payload={}) for _ in range(2)
    ]
    assert facts_digest(facts) == facts_digest(list(reversed(facts)))
