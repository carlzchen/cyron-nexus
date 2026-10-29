"""Graph cache keys must change when existing graph inputs are updated."""

import pytest

from nexus_common.context import task_context
from nexus_common.db import session_scope
from nexus_common.models import Entity, Fact, RegistryFact
from nexus_graph.tasks import _inputs_digest

pytestmark = pytest.mark.integration


def test_graph_digest_changes_when_existing_fact_or_entity_is_updated(seed):
    org = seed.org()
    issuer = seed.entity(org, "company", "发行人甲", public=False)
    holder = seed.entity(org, "company", "股东乙", public=False)
    project = seed.project(org, issuer_id=issuer)
    document = seed.document(org, project, public=False)
    fact_id = seed.fact(
        org,
        project,
        document,
        kind="shareholder",
        subject=holder,
        object_=issuer,
        payload={"holder_name": "股东乙", "company_name": "发行人甲", "ratio": {"value": "0.3"}},
        public=False,
    )
    before = _inputs_digest(org, project)
    assert _inputs_digest(org, project) == before
    with task_context(org, "svc:test"), session_scope(org) as session:
        fact = session.get(Fact, fact_id)
        assert fact is not None
        fact.payload = {**fact.payload, "ratio": {"value": "0.7"}}
    after_fact = _inputs_digest(org, project)
    assert after_fact != before
    with task_context(org, "svc:test"), session_scope(org) as session:
        entity = session.get(Entity, holder)
        assert entity is not None
        entity.name = "股东乙新名称"
    assert _inputs_digest(org, project) != after_fact


def test_graph_digest_changes_when_registry_record_is_corrected(seed):
    org = seed.org()
    issuer = seed.entity(org, "company", "发行人甲", public=False)
    project = seed.project(org, issuer_id=issuer)
    registry_id = seed.registry_fact(
        org, issuer, fact_kind="basic", payload={"name": "发行人甲"}, public=False
    )
    before = _inputs_digest(org, project)
    with task_context(org, "svc:test"), session_scope(org) as session:
        registry = session.get(RegistryFact, registry_id)
        assert registry is not None
        registry.payload = {"name": "发行人甲新名称"}
    assert _inputs_digest(org, project) != before
