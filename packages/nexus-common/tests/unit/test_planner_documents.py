"""Planner regression (X17): only the latest prospectus version is extracted."""

import datetime
import uuid

from nexus_common.documents import DocumentVersion, superseded

T0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)


def _doc(doc_type: str, published: str | None, created_offset: int = 0) -> DocumentVersion:
    return DocumentVersion(
        id=uuid.uuid4(),
        doc_type=doc_type,
        published_at=datetime.date.fromisoformat(published) if published else None,
        created_at=T0 + datetime.timedelta(minutes=created_offset),
    )


def test_latest_published_prospectus_wins_and_others_are_superseded() -> None:
    v1 = _doc("prospectus_filing", "2026-04-28")
    v2 = _doc("prospectus_filing", "2026-07-23")
    v3 = _doc("prospectus_hearing", "2026-09-28")
    v4 = _doc("prospectus_registration", "2026-10-22")
    assert superseded([v1, v2, v3, v4]) == {v1.id, v2.id, v3.id}


def test_same_date_later_stage_wins() -> None:
    filing = _doc("prospectus_filing", "2026-10-22")
    registration = _doc("prospectus_registration", "2026-10-22")
    assert superseded([registration, filing]) == {filing.id}


def test_inquiry_rounds_and_other_documents_are_never_superseded() -> None:
    docs = [
        _doc("inquiry_response", "2026-07-23"),
        _doc("inquiry_response", "2026-09-28"),
        _doc("other", "2026-04-28"),
        _doc("other", "2026-10-22"),
    ]
    assert superseded(docs) == set()


def test_single_prospectus_is_kept() -> None:
    assert superseded([_doc("prospectus_filing", None)]) == set()


def test_unknown_date_loses_to_a_dated_version() -> None:
    undated = _doc("prospectus_filing", None, created_offset=99)
    dated = _doc("prospectus_filing", "2026-04-28")
    assert superseded([undated, dated]) == {undated.id}


def test_a_share_and_hk_groups_are_independent() -> None:
    a_old = _doc("prospectus_filing", "2026-04-28")
    a_new = _doc("prospectus_filing", "2026-07-23")
    hk = _doc("prospectus_hk", "2026-05-01")
    assert superseded([a_old, a_new, hk]) == {a_old.id}
