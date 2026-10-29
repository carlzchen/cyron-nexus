"""T96: upload batch terminal status (F3) and sha256 deduplicated uploads (F4).

Real Postgres (RLS on), fake MinIO and a mocked agent for the ``rerun-rules`` call.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus_common.config import get_settings
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.llm import FakeLLM
from nexus_common.models import Document
from nexus_vault import tasks as vault_tasks
from nexus_vault.service import dispatch, uploads

pytestmark = pytest.mark.integration

ACCOUNT = "6222021234567890"
COUNTERPARTY = "6228480000001111"


def _task_kwargs(org: uuid.UUID, project: uuid.UUID, document_id: uuid.UUID, doc_type: str) -> dict[str, Any]:
    return {
        "org_id": str(org),
        "actor": "user:test-analyst",
        "project_id": str(project),
        "document_id": str(document_id),
        "doc_type": doc_type,
        "trace_id": "trace-t96",
    }


def _capture_dispatch(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _fake(**kwargs: Any) -> str:
        calls.append(kwargs)
        return f"task-{len(calls)}"

    monkeypatch.setattr(dispatch, "dispatch_import_document", _fake)
    return calls


def _capture_rerun(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _fake(**kwargs: Any) -> bool:
        calls.append(kwargs)
        return True

    monkeypatch.setattr(uploads, "request_rules_rerun", _fake)
    return calls


def _file(
    storage: Any, org: uuid.UUID, key: str, content: bytes, doc_type: str, title: str
) -> dict[str, Any]:
    storage.put(org, key, content)
    return {
        "title": title,
        "object_key": key,
        "sha256": hashlib.sha256(content).hexdigest(),
        "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if title.endswith(".xlsx")
        else "application/pdf",
        "doc_type": doc_type,
    }


def _upload(client: TestClient, project: uuid.UUID, files: list[dict[str, Any]]) -> dict[str, Any]:
    response = client.post(
        "/internal/vault/uploads",
        json={"project_id": str(project), "note": "T96", "files": files},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _bank_content(bank_files: Any) -> bytes:
    return bank_files.cmb([["2024/1/5", "1000.00", "51000.00", "甲公司", COUNTERPARTY, "货款"]])


# --- AC1: a successful bank statement import reaches imported (F3) ------------------------------


def test_bank_statement_batch_becomes_imported_after_import(
    seed: Any, make_client: Any, bank_files: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _capture_dispatch(monkeypatch)
    rerun_calls = _capture_rerun(monkeypatch)
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    content = _bank_content(bank_files)
    client = make_client(org, user_id=user)

    body = _upload(
        client,
        project,
        [_file(seed.storage, org, "uploads/t96/bank.xlsx", content, "bank_statement", "流水.xlsx")],
    )
    batch_id = uuid.UUID(body["batch_id"])
    document_id = uuid.UUID(body["files"][0]["document_id"])
    batch = seed.batch_row(org, batch_id)
    assert batch is not None
    assert batch.status == "processing"

    vault_tasks.import_document.apply(kwargs=_task_kwargs(org, project, document_id, "bank_statement")).get()

    batch = seed.batch_row(org, batch_id)
    assert batch is not None
    assert batch.status == "imported"
    assert rerun_calls == [{"org_id": org, "project_id": project}]


# --- AC2: same sha256 uploaded twice is attached to the new batch (F4) --------------------------


def test_duplicate_sha_upload_lists_one_file_and_reaches_terminal(
    seed: Any, make_client: Any, bank_files: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatches = _capture_dispatch(monkeypatch)
    _capture_rerun(monkeypatch)
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    content = _bank_content(bank_files)
    client = make_client(org, user_id=user)

    first = _upload(
        client,
        project,
        [_file(seed.storage, org, "uploads/t96/first.xlsx", content, "bank_statement", "流水.xlsx")],
    )
    document_id = uuid.UUID(first["files"][0]["document_id"])
    first_batch = uuid.UUID(first["batch_id"])
    vault_tasks.import_document.apply(kwargs=_task_kwargs(org, project, document_id, "bank_statement")).get()
    assert seed.batch_row(org, first_batch).status == "imported"

    # Same bytes, new object key: the document is reused but must be registered in the new batch.
    second = _upload(
        client,
        project,
        [_file(seed.storage, org, "uploads/t96/second.xlsx", content, "bank_statement", "流水.xlsx")],
    )
    second_batch = uuid.UUID(second["batch_id"])
    assert [item["document_id"] for item in second["files"]] == [str(document_id)]
    assert len(dispatches) == 2

    with session_scope(org) as session:
        documents = list(
            session.execute(
                select(Document).where(
                    Document.upload_batch_id == second_batch,
                    Document.is_deleted == 0,
                )
            ).scalars()
        )
    assert [row.id for row in documents] == [document_id]

    # The re-dispatched task is idempotent (same task_key) but still refreshes the new batch.
    vault_tasks.import_document.apply(kwargs=_task_kwargs(org, project, document_id, "bank_statement")).get()
    second_row = seed.batch_row(org, second_batch)
    assert second_row is not None
    assert second_row.status == "imported"


# --- AC3: confirming a bank import asks agent to rerun private rules once ------------------------


@respx.mock
def test_confirmed_bank_import_triggers_rerun_rules_once(
    seed: Any, make_client: Any, bank_files: Any
) -> None:
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    document = seed.document(
        org,
        project,
        content=_bank_content(bank_files),
        title="流水.xlsx",
    )
    client = make_client(org, user_id=user)

    proposed = client.post(
        "/internal/vault/bank/imports",
        json={"project_id": str(project), "document_id": str(document.id)},
    )
    assert proposed.status_code == 201, proposed.text
    import_id = proposed.json()["import_id"]

    agent_url = get_settings().agent_url.rstrip("/")
    route = respx.post(f"{agent_url}/internal/agent/projects/{project}/rerun-rules").mock(
        return_value=httpx.Response(200, json={})
    )
    assert not route.called

    confirmed = client.post(
        f"/internal/vault/bank/imports/{import_id}/confirm",
        json={
            "account": {
                "holder_name": "发行人甲股份有限公司",
                "bank_name": "招商银行",
                "account_no": ACCOUNT,
                "account_type": "corporate",
                "currency": "CNY",
            }
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "imported"
    assert route.call_count == 1
    assert route.calls[0].request.method == "POST"


# --- edge case: one file fails and one succeeds -> failed (all files terminal) -------------------


def test_mixed_batch_is_failed_only_after_every_file_is_terminal(
    seed: Any, make_client: Any, bank_files: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _capture_dispatch(monkeypatch)
    monkeypatch.setattr(dispatch, "dispatch_private_extraction", lambda **kwargs: "extract-1")
    _capture_rerun(monkeypatch)
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    good = _bank_content(bank_files)
    bad = b"%PDF-1.7 synthetic contract without available local model"
    client = make_client(org, user_id=user)

    body = _upload(
        client,
        project,
        [
            _file(seed.storage, org, "uploads/t96/good.xlsx", good, "bank_statement", "流水.xlsx"),
            _file(seed.storage, org, "uploads/t96/bad.pdf", bad, "contract", "合同.pdf"),
        ],
    )
    batch_id = uuid.UUID(body["batch_id"])
    by_type = {item["doc_type"]: uuid.UUID(item["document_id"]) for item in body["files"]}

    with FakeLLM.installed() as fake:
        fake.add("map_columns", RuntimeError("local vLLM connection refused"))
        with pytest.raises(NexusError):
            vault_tasks.import_document.apply(
                kwargs=_task_kwargs(org, project, by_type["contract"], "contract")
            ).get()

    # One sibling is still running: the batch must not be terminal yet.
    batch = seed.batch_row(org, batch_id)
    assert batch is not None
    assert batch.status == "processing"

    vault_tasks.import_document.apply(
        kwargs=_task_kwargs(org, project, by_type["bank_statement"], "bank_statement")
    ).get()

    batch = seed.batch_row(org, batch_id)
    assert batch is not None
    assert batch.status == "failed"


def test_private_batch_waits_for_parse_and_extract_and_tracks_retry(
    seed: Any, make_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_common.context import task_context
    from nexus_common.models import PipelineTask
    from nexus_common.upload_status import effective_upload_status, refresh_upload_status

    _capture_dispatch(monkeypatch)
    _capture_rerun(monkeypatch)
    monkeypatch.setattr(vault_tasks, "ensure_local_model_available", lambda **kwargs: None)
    monkeypatch.setattr(dispatch, "dispatch_private_extraction", lambda **kwargs: "extract-id")
    org, project = seed.org(), None
    project = seed.project(org)
    user = seed.user(org)
    body = _upload(
        make_client(org, user_id=user),
        project,
        [_file(seed.storage, org, "uploads/private-test.pdf", b"%PDF test", "contract", "合同.pdf")],
    )
    batch_id = uuid.UUID(body["batch_id"])
    doc_id = uuid.UUID(body["files"][0]["document_id"])
    vault_tasks.import_document.apply(kwargs=_task_kwargs(org, project, doc_id, "contract")).get()
    assert seed.batch_row(org, batch_id).status == "processing"
    with task_context(org, "svc:test"), session_scope(org) as session:
        document = session.get(Document, doc_id)
        assert document is not None
        document.parse_status = "parsed"
        task = PipelineTask(
            org_id=org,
            project_id=project,
            document_id=doc_id,
            run_no=1,
            step="extract",
            task_key=f"{project}:extract_private:{doc_id}:v1",
            status="failed",
            created_by="svc:test",
            updated_by="svc:test",
        )
        session.add(task)
    refresh_upload_status(org, doc_id)
    assert seed.batch_row(org, batch_id).status == "failed"
    with task_context(org, "svc:test"), session_scope(org) as session:
        task = session.scalar(
            select(PipelineTask).where(PipelineTask.task_key == f"{project}:extract_private:{doc_id}:v1")
        )
        assert task is not None
        task.status = "running"
    refresh_upload_status(org, doc_id)
    assert seed.batch_row(org, batch_id).status == "processing"
    with task_context(org, "svc:test"), session_scope(org) as session:
        task = session.scalar(
            select(PipelineTask).where(PipelineTask.task_key == f"{project}:extract_private:{doc_id}:v1")
        )
        assert task is not None
        task.status = "succeeded"
    # The API projection must be correct even if a worker callback was lost.
    with session_scope(org) as session:
        from nexus_common.models import UploadBatch

        batch = session.get(UploadBatch, batch_id)
        assert batch is not None
        assert batch.status == "processing"
        assert effective_upload_status(session, batch) == "imported"
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: refresh_upload_status(org, doc_id), range(8)))
    assert seed.batch_row(org, batch_id).status == "imported"


def test_private_upload_does_not_rerun_rules_before_extraction(
    seed: Any, make_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _capture_dispatch(monkeypatch)
    reruns = _capture_rerun(monkeypatch)
    monkeypatch.setattr(vault_tasks, "ensure_local_model_available", lambda **kwargs: None)
    monkeypatch.setattr(dispatch, "dispatch_private_extraction", lambda **kwargs: "extract-id")
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    body = _upload(
        make_client(org, user_id=user),
        project,
        [_file(seed.storage, org, "uploads/early.pdf", b"%PDF test", "contract", "合同.pdf")],
    )
    document = uuid.UUID(body["files"][0]["document_id"])
    vault_tasks.import_document.apply(kwargs=_task_kwargs(org, project, document, "contract")).get()
    assert reruns == []


def test_kyb_bank_confirmation_marks_pending_and_schedules_refresh(
    seed: Any, make_client: Any, bank_files: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_common.celery_app import app
    from nexus_common.models import Project
    from nexus_common.ubo_status import PENDING_PRIVATE_REVIEW

    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    with session_scope(org) as session:
        row = session.get(Project, project)
        assert row is not None
        row.scenario = "kyb"
        row.exchange = None
        row.board = None
        row.external_ref = None
        row.issuer_key = f"kyb:{uuid.uuid4().hex[:18].upper()}"
    document = seed.document(org, project, content=_bank_content(bank_files), title="流水.xlsx")
    client = make_client(org, user_id=user)
    proposed = client.post(
        "/internal/vault/bank/imports", json={"project_id": str(project), "document_id": str(document.id)}
    )
    assert proposed.status_code == 201, proposed.text
    sent: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(app, "send_task", lambda name, **kwargs: sent.append((name, kwargs)))
    confirmed = client.post(
        f"/internal/vault/bank/imports/{proposed.json()['import_id']}/confirm",
        json={
            "account": {
                "holder_name": "发行人甲股份有限公司",
                "bank_name": "招商银行",
                "account_no": ACCOUNT,
                "account_type": "corporate",
                "currency": "CNY",
            }
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "imported"
    assert len(sent) == 1
    assert sent[0][0] == "agent.refresh_private_kyb"
    assert sent[0][1]["kwargs"]["project_id"] == str(project)
    with session_scope(org) as session:
        row = session.get(Project, project)
        assert row is not None
        assert row.completeness == "incomplete"
        assert PENDING_PRIVATE_REVIEW in (row.status_reason or "")
