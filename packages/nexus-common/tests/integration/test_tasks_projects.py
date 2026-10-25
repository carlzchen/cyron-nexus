"""Integration tests for nexus_common.tasks (idempotency) and nexus_common.projects (state machine) — T06."""

from __future__ import annotations

import uuid

import psycopg
import pytest
from sqlalchemy import select

from nexus_common.context import task_context
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import Document, PipelineTask, Project, ProjectGroup, ProjectStatusChange
from nexus_common.projects import mark_partial_reason, raise_degraded_level, transition
from nexus_common.tasks import begin, fail, finish

pytestmark = pytest.mark.integration


class GroupRepository(Repository[ProjectGroup]):
    model = ProjectGroup


class ProjectRepository(Repository[Project]):
    model = Project


class DocumentRepository(Repository[Document]):
    model = Document


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


@pytest.fixture(scope="module", autouse=True)
def _fresh_engine(pg_urls: dict[str, str]) -> None:
    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def org(pg_urls: dict[str, str]) -> uuid.UUID:
    """orgs has no RLS and nexus_app only has SELECT, so seed it with the owner role."""
    org_id = uuid.uuid4()
    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) VALUES (%s,%s,'n','broker','t','t')",
            (org_id, f"o-{org_id.hex[:8]}"),
        )
    return org_id


@pytest.fixture
def project(org: uuid.UUID) -> uuid.UUID:
    with task_context(org, "svc:test"):
        with session_scope(org) as session:
            group = GroupRepository(session).add(
                org_id=org,
                code=f"g-{uuid.uuid4().hex[:10]}",
                name="Group",
            )
            row = ProjectRepository(session).add(
                org_id=org,
                group_id=group.id,
                scenario="cn_ipo",
                issuer_key=f"sse:{uuid.uuid4().hex[:10]}",
                title="ACME 招股书",
                exchange="sse",
                board="main",
                status="created",
                current_run_no=1,
            )
    return row.id


def _public_document() -> uuid.UUID:
    with session_scope(None) as session:
        row = DocumentRepository(session).add(
            source="sse",
            doc_type="prospectus_filing",
            title="招股说明书（合成样本）",
            object_key=f"docs-public/sse/{uuid.uuid4().hex}.pdf",
            sha256=uuid.uuid4().hex + uuid.uuid4().hex,
            mime_type="application/pdf",
            org_id=None,
        )
    return row.id


def _task_row(org: uuid.UUID, key: str) -> PipelineTask:
    with session_scope(org) as session:
        query = select(PipelineTask).where(PipelineTask.task_key == key)
        return session.execute(query).scalar_one()


def _project_row(org: uuid.UUID, project_id: uuid.UUID) -> Project:
    with session_scope(org) as session:
        query = select(Project).where(Project.id == project_id)
        return session.execute(query).scalar_one()


def _history(org: uuid.UUID, project_id: uuid.UUID) -> list[ProjectStatusChange]:
    query = select(ProjectStatusChange).where(ProjectStatusChange.project_id == project_id)
    query = query.order_by(ProjectStatusChange.created_at)
    with session_scope(org) as session:
        return list(session.execute(query).scalars().all())


def _start(
    org: uuid.UUID,
    project_id: uuid.UUID,
    key: str,
    step: str,
    celery_id: str = "celery-1",
    document_id: uuid.UUID | None = None,
) -> dict | None:
    return begin(
        task_key=key,
        step=step,
        org_id=org,
        project_id=project_id,
        celery_id=celery_id,
        document_id=document_id,
    )


def test_ac1_begin_returns_the_saved_result_when_the_task_already_succeeded(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    key = f"{project}:ingest:run1:v1"
    saved = {"document_ids": [str(uuid.uuid4())], "missing": []}

    with task_context(org, "svc:test"):
        assert _start(org, project, key, "ingest") is None
        assert finish(task_key=key, result=saved) == saved

        # A redelivered task short-circuits with the stored result instead of running again.
        redelivered = _start(org, project, key, "ingest", celery_id="celery-2")
        assert redelivered == saved

    row = _task_row(org, key)
    assert row.status == "succeeded"
    assert row.result == saved
    # The succeeded row is untouched by the second begin (no new attempt was executed).
    assert row.attempts == 1
    assert row.celery_id == "celery-1"


def test_begin_inserts_a_running_row_and_counts_attempts(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    key = f"{project}:enrich:digest:v1"

    with task_context(org, "svc:worker"):
        assert _start(org, project, key, "enrich") is None

    row = _task_row(org, key)
    assert (row.status, row.attempts, row.run_no, row.step) == ("running", 1, 1, "enrich")
    assert (row.created_by, row.updated_by) == ("svc:worker", "svc:worker")
    assert row.started_at is not None
    assert row.finished_at is None

    with task_context(org, "svc:worker"):
        assert _start(org, project, key, "enrich", celery_id="celery-2") is None

    retried = _task_row(org, key)
    assert (retried.status, retried.attempts, retried.celery_id) == ("running", 2, "celery-2")


def test_begin_records_document_id_for_per_document_steps(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    document_id = _public_document()
    key = f"{project}:parse:{document_id}:v1"

    with task_context(org, "svc:test"):
        _start(org, project, key, "parse", document_id=document_id)

    assert _task_row(org, key).document_id == document_id


def test_ac2_transition_created_to_ingesting_writes_one_history_row(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    with task_context(org, "svc:test"):
        assert transition(project, "created", "ingesting", reason="run 1") is True

    assert _project_row(org, project).status == "ingesting"
    history = _history(org, project)
    assert len(history) == 1
    assert (
        history[0].from_status,
        history[0].to_status,
        history[0].reason,
        history[0].created_by,
    ) == ("created", "ingesting", "run 1", "svc:test")


def test_ac3_second_transition_from_a_stale_status_returns_false(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    with task_context(org, "svc:test"):
        assert transition(project, "created", "ingesting") is True
        # The project has already moved on; the conditional UPDATE matches no row.
        assert transition(project, "created", "ingesting") is False

    assert len(_history(org, project)) == 1


def test_ac4_created_to_done_is_rejected_before_touching_the_database(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    with task_context(org, "svc:test"), pytest.raises(ValueError, match="created -> done"):
        transition(project, "created", "done")

    assert _project_row(org, project).status == "created"
    assert _history(org, project) == []


def test_ac5_fail_dead_marks_the_task_dead(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    key = f"{project}:graph:digest:v1"

    with task_context(org, "svc:test"):
        _start(org, project, key, "graph")
        fail(task_key=key, error="timeout", dead=True)

    row = _task_row(org, key)
    assert row.status == "dead"
    assert (row.error_code, row.last_error) == ("timeout", "timeout")
    assert row.finished_at is not None


def test_begin_clears_error_code_left_by_a_previous_failure(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    """A retried task must not keep the previous attempt's error (review: stale error_code on screen)."""
    key = f"{project}:ingest:run1:v1"

    with task_context(org, "svc:test"):
        _start(org, project, key, "ingest")
        fail(task_key=key, error="timeout", dead=False)
        failed = _task_row(org, key)
        assert (failed.status, failed.error_code) == ("failed", "timeout")

        assert _start(org, project, key, "ingest", celery_id="celery-2") is None
        retried = _task_row(org, key)
        assert retried.status == "running"
        assert retried.error_code is None
        assert retried.last_error is None
        assert retried.finished_at is None
        assert retried.attempts == 2


def test_fail_then_begin_clears_the_error_and_finish_recovers(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    key = f"{project}:resolve:digest:v1"

    with task_context(org, "svc:test"):
        _start(org, project, key, "resolve")
        fail(task_key=key, error="boom: not an error code", dead=False)
        assert _task_row(org, key).status == "failed"
        assert _task_row(org, key).error_code is None

        assert _start(org, project, key, "resolve", celery_id="celery-2") is None
        retried = _task_row(org, key)
        assert (retried.status, retried.attempts, retried.last_error) == ("running", 2, None)

        finish(task_key=key, result={"facts_linked": 0})

    finished = _task_row(org, key)
    assert finished.status == "succeeded"
    assert finished.result == {"facts_linked": 0}


def test_edge_raise_degraded_level_only_increases(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    with task_context(org, "svc:test"):
        raise_degraded_level(project, 3)
    assert _project_row(org, project).degraded_level == 3

    with task_context(org, "svc:test"):
        raise_degraded_level(project, 1)
    assert _project_row(org, project).degraded_level == 3

    with task_context(org, "svc:test"):
        raise_degraded_level(project, 4)
    assert _project_row(org, project).degraded_level == 4

    with pytest.raises(ValueError, match="degraded level"):
        raise_degraded_level(project, 5)


def test_mark_partial_reason_appends_and_keeps_the_last_2000_chars(
    org: uuid.UUID,
    project: uuid.UUID,
) -> None:
    with task_context(org, "svc:test"):
        mark_partial_reason(project, "missing: 招股书")
        mark_partial_reason(project, "parse failed: doc-1")

    assert _project_row(org, project).status_reason == "missing: 招股书\nparse failed: doc-1"

    with task_context(org, "svc:test"):
        mark_partial_reason(project, "x" * 2500)

    truncated = _project_row(org, project).status_reason
    assert truncated is not None
    assert len(truncated) == 2000
    assert set(truncated) == {"x"}


@pytest.mark.integration
def test_begin_without_run_no_on_never_started_project_uses_run_1(pg_urls: dict[str, str]) -> None:
    """Integration seam (wave-2 review): services call begin() without run_no; a project with
    current_run_no = 0 must still produce a valid pipeline_tasks row (run_no >= 1)."""
    import uuid as _uuid

    import psycopg

    from nexus_common.db import reset_engine, session_scope
    from nexus_common.models import PipelineTask
    from nexus_common.tasks import begin

    reset_engine()
    owner = pg_urls["owner"].replace("postgresql+psycopg://", "postgresql://")
    org, grp, proj = _uuid.uuid4(), _uuid.uuid4(), _uuid.uuid4()
    with psycopg.connect(owner, autocommit=True) as c:
        c.execute(
            "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) VALUES (%s,%s,'n','broker','t','t')",
            (org, f"o-{org.hex[:8]}"),
        )
    with psycopg.connect(pg_urls["app"].replace("postgresql+psycopg://", "postgresql://")) as c:
        c.execute("SELECT set_config('app.org_id', %s, true)", (str(org),))
        c.execute(
            "INSERT INTO project_groups(id,org_id,code,name,created_by,updated_by) VALUES (%s,%s,'g','g','t','t')",
            (grp, org),
        )
        c.execute(
            "INSERT INTO projects(id,org_id,group_id,scenario,exchange,issuer_key,title,created_by,updated_by) "
            "VALUES (%s,%s,%s,'cn_ipo','sse',%s,'t','t','t')",
            (proj, org, grp, f"sse:{proj.hex[:8]}"),
        )
        c.commit()
    key = f"{proj}:graph:seam:v1"
    assert begin(task_key=key, step="graph", org_id=org, project_id=proj, celery_id="") is None
    with session_scope(org) as s:
        row = s.query(PipelineTask).filter(PipelineTask.task_key == key).one()
        assert row.run_no == 1
