"""Private uploads must be parsed before the extraction worker sees them."""

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from nexus_vault.service import dispatch


def test_private_dispatch_chains_parse_then_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[Any] = []

    def fake_chain(*steps: Any) -> Any:
        captured.extend(steps)
        return SimpleNamespace(apply_async=lambda: SimpleNamespace(id="extract-id"))

    monkeypatch.setattr(dispatch, "chain", fake_chain)
    org, project, document = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    task_id = dispatch.dispatch_private_extraction(
        org_id=org,
        actor="svc:test",
        project_id=project,
        document_id=document,
        doc_type="contract",
        trace_id="trace",
        run_no=7,
    )
    assert task_id == "extract-id"
    parse, extract = captured
    assert parse.task == "parse.parse_document"
    assert extract.task == "extract.extract_private_document"
    assert parse.immutable
    assert extract.immutable
    assert parse.options["queue"] == "parse"
    assert extract.options["queue"] == "extract"
    assert parse.kwargs["run_no"] == extract.kwargs["run_no"] == 7
    assert parse.kwargs["document_id"] == extract.kwargs["document_id"] == str(document)
    assert "doc_type" not in parse.kwargs
    assert extract.kwargs["doc_type"] == "contract"
