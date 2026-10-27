"""KYB exports only use current, scoped, successfully computed owner projections."""

from typing import Any

import pytest
from sqlalchemy import select

from nexus_agent.service.exports import SqlExportRepository
from nexus_common.context import task_context
from nexus_common.db import session_scope
from nexus_common.models import Project, RuleRun, RuleSet, UboResult

pytestmark = pytest.mark.integration


def test_kyb_export_loads_only_current_issuer_and_latest_successful_run(seed: Any) -> None:
    org = seed.org()
    project_id = seed.project(org, scenario="kyb")
    issuer = seed.entity("受审企业")
    person = seed.entity("受益人")
    other = seed.entity("其他主体")
    with task_context(org, "svc:test"), session_scope(org) as session:
        project = session.get(Project, project_id)
        assert project is not None
        project.issuer_entity_id = issuer
        rule_set = session.execute(
            select(RuleSet).where(RuleSet.code == "kyb_ubo", RuleSet.is_active.is_(True))
        ).scalar_one()
        run = RuleRun(
            org_id=org,
            project_id=project_id,
            rule_set_id=rule_set.id,
            status="succeeded",
            graph_backend="neo4j",
            coverage=[],
            ubo_entity_id=issuer,
            ubo_revision=1,
            ubo_incomplete=True,
            created_by="test",
            updated_by="test",
        )
        session.add(run)
        session.flush()
        run_id = run.id
        for subject, name in ((issuer, "正确受益人"), (other, "其他主体的受益人")):
            session.add(
                UboResult(
                    org_id=org,
                    project_id=project_id,
                    entity_id=subject,
                    person_entity_id=person,
                    person_name=name,
                    ratio="0.35",
                    control_type="equity_25",
                    path=[],
                    incomplete=True,
                    rule_run_id=run_id,
                    created_by="test",
                    updated_by="test",
                )
            )
    ctx = SqlExportRepository().load_context(org, project_id)
    assert ctx.ubo_rule_run_id == run_id
    assert [owner.person_name for owner in ctx.ubo_owners] == ["正确受益人"]
    assert ctx.ubo_owners[0].incomplete is True
    seed.run(org, project_id, run_no=1)
    running_ctx = SqlExportRepository().load_context(org, project_id)
    assert not running_ctx.ubo_owners
    assert running_ctx.ubo_rule_run_id is None
    with task_context(org, "svc:test"), session_scope(org) as session:
        row = session.get(RuleRun, run_id)
        assert row is not None
        row.status = "failed"
    ctx = SqlExportRepository().load_context(org, project_id)
    assert not ctx.ubo_owners
    assert ctx.ubo_rule_run_id is None
