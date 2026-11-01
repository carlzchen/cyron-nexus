"""OCR fallback chain and parse-task wiring: MinerU -> Docling + EasyOCR -> needs_manual (T55)."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, ClassVar

import pytest

from nexus_common.errors import NexusError
from nexus_parse_worker import tasks as parse_tasks
from nexus_parse_worker.repo.persistence import ParseStats
from nexus_parse_worker.service import ocr
from nexus_parse_worker.service.parsers import ParsedDoc, ParsedPage


@dataclass
class _Document:
    id: uuid.UUID
    org_id: uuid.UUID | None
    parse_status: str = "pending"
    page_count: int | None = None


class _RunRepo:
    rows: ClassVar[list[dict[str, Any]]] = []
    retired: ClassVar[list[uuid.UUID]] = []

    def __init__(self, _session: Any) -> None:
        pass

    def retire_for_document(self, document_id: uuid.UUID) -> None:
        type(self).retired.append(document_id)

    def add_run(self, **values: Any) -> None:
        type(self).rows.append(values)


class _PageRepo:
    updates: ClassVar[list[tuple[int, dict[str, Any]]]] = []

    def __init__(self, _session: Any) -> None:
        pass

    def update_ocr(self, _document_id: uuid.UUID, page_no: int, **values: Any) -> None:
        type(self).updates.append((page_no, values))

    def mark_chunks_ocr(self, _document_id: uuid.UUID, _page_no: int) -> None:
        pass


@contextmanager
def _fake_session(_org_id: uuid.UUID | None):
    yield object()


def _fake_stats(document: _Document, parsed: ParsedDoc) -> ParseStats:
    needs_manual = sum(1 for page in parsed.pages if page.status == "needs_manual")
    return ParseStats(
        document_id=document.id,
        parse_status="partial" if needs_manual else "parsed",
        pages=len(parsed.pages),
        pages_needing_attention=needs_manual,
        sections=0,
        tables=0,
        chunks=0,
        embedded=0,
        degraded_level=0,
    )


def _install_task_fakes(
    monkeypatch: pytest.MonkeyPatch, document: _Document, parsed: ParsedDoc, outcome: ocr.OcrOutcome
) -> None:
    class _DocRepo:
        def __init__(self, _session: Any) -> None:
            pass

        def get(self, _document_id: uuid.UUID) -> _Document:
            return document

        def update_parse_state(self, *_args: Any, **_kwargs: Any) -> None:
            pass

    def _persist(_session: Any, *, document: _Document, parsed: ParsedDoc, **_kwargs: Any) -> ParseStats:
        return _fake_stats(document, parsed)

    monkeypatch.setattr(parse_tasks, "session_scope", _fake_session)
    monkeypatch.setattr(parse_tasks, "DocumentRepo", _DocRepo)
    monkeypatch.setattr(parse_tasks, "load_pdf", lambda _document: b"%PDF-1.7 fake")
    monkeypatch.setattr(parse_tasks, "parse_pdf", lambda _data, **_kwargs: parsed)
    monkeypatch.setattr(parse_tasks, "run_ocr_chain", lambda *_args, **_kwargs: outcome)
    monkeypatch.setattr(parse_tasks, "build_sections", lambda _parsed: [])
    monkeypatch.setattr(parse_tasks, "make_retrieval_chunks", lambda _parsed, _sections: [])
    monkeypatch.setattr(parse_tasks, "embed_texts", lambda texts: [None] * len(texts))
    monkeypatch.setattr(parse_tasks, "write_page_images", lambda _document, _data: {})
    monkeypatch.setattr(parse_tasks, "persist_document", _persist)
    monkeypatch.setattr(parse_tasks, "OcrRunRepo", _RunRepo)
    monkeypatch.setattr(parse_tasks, "PageOcrRepo", _PageRepo)
    _RunRepo.rows = []
    _RunRepo.retired = []
    _PageRepo.updates = []


def _scan_pages() -> list[ParsedPage]:
    return [
        ParsedPage(page_no=1, text="第一页有足够多的正文文字，不属于扫描页。", parser="pymupdf"),
        ParsedPage(page_no=2, text="", parser="pymupdf", status="needs_manual"),
    ]


def test_ac2_mineru_circuit_open_falls_back_to_easyocr_and_writes_two_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC2: MinerU circuit open -> Docling + EasyOCR; both attempts are written to ocr_runs."""
    pages = _scan_pages()
    parsed = ParsedDoc(pages=pages)

    def _mineru_open(_data: bytes) -> dict[int, ocr.EnginePage]:
        raise NexusError("UPSTREAM_UNAVAILABLE", "circuit 'mineru' is open")

    monkeypatch.setattr(ocr, "_call_mineru_ocr", _mineru_open)
    monkeypatch.setattr(ocr, "_image_page_numbers", lambda _data: {2})
    monkeypatch.setattr(
        ocr,
        "_easyocr_page",
        lambda _data, page_no: ocr.EnginePage(
            page_no=page_no, text="EasyOCR 识别正文。", tables=[], confidence=0.88
        ),
    )
    outcome = ocr.run_ocr_chain(b"%PDF fake", pages, threshold=0.80)

    document = _Document(id=uuid.uuid4(), org_id=uuid.uuid4())
    _install_task_fakes(monkeypatch, document, parsed, outcome)

    result = parse_tasks._parse_document(document.id, document.org_id or uuid.uuid4())

    assert [(attempt.engine, attempt.status) for attempt in outcome.pages[2].attempts] == [
        ("mineru", "failed"),
        ("easyocr", "ok"),
    ]
    assert outcome.pages[2].attempts[0].error == "circuit_open"
    assert outcome.pages[2].engine == "easyocr"
    assert result["parse_status"] == "parsed"
    assert result["ocr_pages"] == 1
    assert result["ocr_low_confidence"] == 0
    assert result["ocr_failed"] == 0
    assert [(row["engine"], row["status"]) for row in _RunRepo.rows] == [
        ("mineru", "failed"),
        ("easyocr", "ok"),
    ]
    assert _RunRepo.retired == [document.id]
    page_no, update = _PageRepo.updates[0]
    assert page_no == 2
    assert update["text_source"] == "ocr"
    assert update["ocr_engine"] == "easyocr"
    assert update["ocr_confidence"] == pytest.approx(0.88)
    assert update["status"] == "ok"
    assert [entry["engine"] for entry in update["ocr_chain"]] == ["mineru", "easyocr"]


def test_ac4_whole_chain_failure_marks_needs_manual_and_parse_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC4: both engines fail -> page needs_manual, other pages continue, parse_status=partial."""
    pages = _scan_pages()
    parsed = ParsedDoc(pages=pages)
    outcome = ocr.OcrOutcome(
        candidates={2},
        pages={
            2: ocr.OcrPageResult(
                page_no=2,
                status="needs_manual",
                attempts=[
                    ocr.OcrAttempt(2, "mineru", "failed", None, 5, None, "timeout"),
                    ocr.OcrAttempt(2, "easyocr", "failed", None, 9, None, "importerror"),
                ],
            )
        },
    )
    document = _Document(id=uuid.uuid4(), org_id=uuid.uuid4())
    _install_task_fakes(monkeypatch, document, parsed, outcome)

    result = parse_tasks._parse_document(document.id, document.org_id or uuid.uuid4())

    assert parsed.pages[1].status == "needs_manual"
    assert result["parse_status"] == "partial"
    assert result["pages"] == 2
    assert result["ocr_pages"] == 1
    assert result["ocr_low_confidence"] == 0
    assert result["ocr_failed"] == 1
    page_no, update = _PageRepo.updates[0]
    assert page_no == 2
    assert update["status"] == "needs_manual"
    assert update["text_source"] == "none"
    assert update["ocr_engine"] is None
    assert update["ocr_confidence"] is None
    assert [entry["status"] for entry in update["ocr_chain"]] == ["failed", "failed"]
    assert [row["error"] for row in _RunRepo.rows] == ["timeout", "importerror"]


def test_public_document_keeps_page_metadata_without_ocr_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Public docs are platform rows; ocr_runs is strict-org, so only pages.ocr_chain is written."""
    pages = _scan_pages()
    parsed = ParsedDoc(pages=pages)
    outcome = ocr.OcrOutcome(
        candidates={2},
        pages={
            2: ocr.OcrPageResult(
                page_no=2,
                status="ok",
                engine="mineru",
                confidence=0.93,
                structure_ok=True,
                text="公开文档的扫描页文本。",
                attempts=[ocr.OcrAttempt(2, "mineru", "ok", 0.93, 12, True)],
            )
        },
    )
    document = _Document(id=uuid.uuid4(), org_id=None)
    _install_task_fakes(monkeypatch, document, parsed, outcome)

    result = parse_tasks._parse_document(document.id, uuid.uuid4())

    assert result["ocr_pages"] == 1
    assert result["ocr_low_confidence"] == 0
    assert result["ocr_failed"] == 0
    assert _RunRepo.rows == []
    assert _RunRepo.retired == []
    page_no, update = _PageRepo.updates[0]
    assert page_no == 2
    assert update["text_source"] == "ocr"
    assert update["ocr_engine"] == "mineru"
    assert update["ocr_chain"] == [
        {"engine": "mineru", "status": "ok", "confidence": 0.93, "duration_ms": 12}
    ]


def test_already_parsed_document_does_not_ocr_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Edge case: a parsed document is returned as statistics; no OCR and no new ocr_runs rows."""
    document = _Document(id=uuid.uuid4(), org_id=None, parse_status="parsed", page_count=2)

    class _DocRepo:
        def __init__(self, _session: Any) -> None:
            pass

        def get(self, _document_id: uuid.UUID) -> _Document:
            return document

    @contextmanager
    def _session(_org_id: uuid.UUID | None):
        yield object()

    def _must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("an already parsed document must not be OCR'd again")

    monkeypatch.setattr(parse_tasks, "session_scope", _session)
    monkeypatch.setattr(parse_tasks, "DocumentRepo", _DocRepo)
    monkeypatch.setattr(parse_tasks, "parse_pdf", _must_not_run)
    monkeypatch.setattr(parse_tasks, "run_ocr_chain", _must_not_run)
    monkeypatch.setattr(
        parse_tasks,
        "collect_stats",
        lambda _session, _document: ParseStats(
            document_id=document.id,
            parse_status="parsed",
            pages=2,
            pages_needing_attention=0,
            sections=0,
            tables=0,
            chunks=0,
            embedded=0,
            degraded_level=0,
        ),
    )
    monkeypatch.setattr(parse_tasks, "OcrRunRepo", _RunRepo)
    _RunRepo.rows = []

    result = parse_tasks._parse_document(document.id, uuid.uuid4())

    assert result["parse_status"] == "parsed"
    assert result["pages"] == 2
    assert "ocr_pages" not in result
    assert "ocr_low_confidence" not in result
    assert "ocr_failed" not in result
    assert _RunRepo.rows == []


def test_mineru_missing_page_falls_back_per_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """MinerU may read some pages; a candidate page absent from its response is retried with EasyOCR."""
    pages = _scan_pages()
    monkeypatch.setattr(ocr, "_call_mineru_ocr", lambda _data: {})
    monkeypatch.setattr(ocr, "_image_page_numbers", lambda _data: {2})
    monkeypatch.setattr(
        ocr,
        "_easyocr_page",
        lambda _data, page_no: ocr.EnginePage(
            page_no=page_no, text="兜底识别文本。", tables=[], confidence=0.91
        ),
    )

    outcome = ocr.run_ocr_chain(b"%PDF fake", pages, threshold=0.80)

    result = outcome.pages[2]
    assert [attempt.status for attempt in result.attempts] == ["failed", "ok"]
    assert result.attempts[0].error == "no_text"
    assert result.engine == "easyocr"
    assert result.status == "ok"


def test_private_parse_does_not_send_content_to_embedding_service(monkeypatch: pytest.MonkeyPatch) -> None:
    document = _Document(id=uuid.uuid4(), org_id=uuid.uuid4())
    parsed = ParsedDoc(pages=[ParsedPage(page_no=1, text="private content", parser="pymupdf")])
    _install_task_fakes(monkeypatch, document, parsed, ocr.OcrOutcome())
    options: dict[str, Any] = {}

    def local_only(*args: Any, **kwargs: Any) -> ocr.OcrOutcome:
        options.update(kwargs)
        return ocr.OcrOutcome()

    monkeypatch.setattr(parse_tasks, "run_ocr_chain", local_only)
    monkeypatch.setattr(parse_tasks, "embed_texts", lambda *_: pytest.fail("private text must not leave"))
    parse_tasks._parse_document(document.id, document.org_id)
    assert options["allow_mineru"] is False
