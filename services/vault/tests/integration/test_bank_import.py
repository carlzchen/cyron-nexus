"""Integration tests for bank imports (AC1–AC4 + mapping/row edge cases).

Real Postgres (RLS on), fake MinIO (bytes in memory) and FakeLLM for the unknown-format proposal.
"""

from __future__ import annotations

import datetime
import hashlib
import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus_common.crypto import decrypt
from nexus_common.db import session_scope
from nexus_common.llm import FakeLLM
from nexus_common.models import BankAccount, BankImport, BankTransaction, Document

pytestmark = pytest.mark.integration

ACCOUNT_A = "6222021234567890"
ACCOUNT_B = "6228480000001111"


def _account(account_no: str, *, holder: str = "发行人甲股份有限公司") -> dict[str, Any]:
    return {
        "holder_name": holder,
        "bank_name": "招商银行",
        "account_no": account_no,
        "account_type": "corporate",
        "currency": "CNY",
    }


def _live_import(org_id: uuid.UUID, document_id: uuid.UUID) -> BankImport | None:
    with session_scope(org_id) as session:
        return session.execute(
            select(BankImport).where(BankImport.document_id == document_id, BankImport.is_deleted == 0)
        ).scalar_one_or_none()


def _transactions(org_id: uuid.UUID, import_id: uuid.UUID) -> list[BankTransaction]:
    with session_scope(org_id) as session:
        return list(
            session.execute(
                select(BankTransaction)
                .where(BankTransaction.import_id == import_id, BankTransaction.is_deleted == 0)
                .order_by(BankTransaction.source_row)
            ).scalars()
        )


def _confirm(
    client: TestClient,
    import_id: uuid.UUID,
    account_no: str,
    *,
    expected_status: int = 200,
) -> dict[str, Any]:
    response = client.post(
        f"/internal/vault/bank/imports/{import_id}/confirm",
        json={"account": _account(account_no)},
    )
    assert response.status_code == expected_status, response.text
    return response.json()


def _propose(client: TestClient, project_id: uuid.UUID, document: Any) -> dict[str, Any]:
    response = client.post(
        "/internal/vault/bank/imports",
        json={"project_id": str(project_id), "document_id": str(document.id)},
    )
    assert response.status_code == 201, response.text
    return response.json()


# --- AC1: built-in CMB template ---------------------------------------------------------------


def test_known_template_proposes_then_imports(seed: Any, make_client: Any, bank_files: Any) -> None:
    org = seed.org()
    seed.settings(org, retention_days=30)
    project = seed.project(org)
    user = seed.user(org)
    document = seed.document(
        org,
        project,
        content=bank_files.cmb(
            [
                ["2024/1/5", "1000.00", "51000.00", "甲公司", ACCOUNT_B, "货款"],
                ["", "", "", "", "", ""],
                ["2024/1/6", "-250.50", "50749.50", "乙公司", "6228480000002222", "服务费"],
                ["合计", "-", "50749.50", "", "", ""],
                ["第 1 页 共 2 页", "", "", "", "", ""],
                ["2024年1月7日", "100.00", "50849.50", "丙公司", "6228480000003333", "退款"],
            ]
        ),
        title="招行流水.xlsx",
    )
    client = make_client(org, user_id=user)

    proposed = _propose(client, project, document)
    assert proposed["status"] == "proposed"
    assert proposed["mapping_id"] is not None
    assert proposed["row_count"] == 0
    assert proposed["balance_breaks"] == 0

    row = _live_import(org, document.id)
    assert row is not None
    assert row.status == "proposed"
    assert row.account_id is None
    assert _transactions(org, row.id) == []

    imported = _confirm(client, uuid.UUID(proposed["import_id"]), ACCOUNT_A)
    assert imported["status"] == "imported"
    assert imported["row_count"] == 3  # blank / 合计 / 页脚 rows are not counted
    assert imported["balance_breaks"] == 0
    assert imported["account_id"] is not None

    rows = _transactions(org, uuid.UUID(imported["import_id"]))
    assert [txn.source_row for txn in rows] == [3, 5, 8]
    assert [txn.direction for txn in rows] == ["in", "out", "in"]
    assert rows[0].amount == Decimal("1000.00")
    assert all(txn.balance_ok for txn in rows)


# --- edge case: account is only stored encrypted ------------------------------------------------


def test_account_is_encrypted_and_only_last4_readable(seed: Any, make_client: Any, bank_files: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    document = seed.document(
        org,
        project,
        content=bank_files.cmb([["2024/1/5", "100.00", "100.00", "甲", ACCOUNT_B, "货款"]]),
    )
    client = make_client(org, user_id=user)
    proposed = _propose(client, project, document)
    imported = _confirm(client, uuid.UUID(proposed["import_id"]), ACCOUNT_A)

    with session_scope(org) as session:
        account = session.get(BankAccount, uuid.UUID(imported["account_id"]))
        assert account is not None
        assert ACCOUNT_A.encode() not in bytes(account.account_no_enc)
        assert account.account_last4 == ACCOUNT_A[-4:]
        assert decrypt(bytes(account.account_no_enc)) == ACCOUNT_A
    # the transaction stores the counterparty account encrypted as well
    rows = _transactions(org, uuid.UUID(imported["import_id"]))
    assert rows[0].counterparty_acct_enc is not None
    assert ACCOUNT_B.encode() not in bytes(rows[0].counterparty_acct_enc or b"")
    assert rows[0].counterparty_last4 == ACCOUNT_B[-4:]


# --- AC2: unknown format -> proposed mapping, nothing imported ----------------------------------


def test_unknown_format_is_proposed_and_not_imported(seed: Any, make_client: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    csv = ("日期,金额,对方,摘要\n2024.01.05,-100.00,甲公司,付款\n2024.01.06,200.00,乙公司,收款\n").encode()
    document = seed.document(org, project, content=csv, title="未知银行.csv", mime_type="text/csv")
    client = make_client(org, user_id=user)

    with FakeLLM.installed() as fake:
        fake.add(
            "map_columns",
            {
                "header_row": 1,
                "columns": {
                    "txn_at": "日期",
                    "amount": "金额",
                    "counterparty_name": "对方",
                    "summary": "摘要",
                },
                "date_formats": ["%Y.%m.%d"],
            },
        )
        proposed = _propose(client, project, document)

    assert proposed["status"] == "proposed"
    assert proposed["mapping_id"] is None
    assert proposed["proposed_mapping"]["columns"]["txn_at"] == "日期"
    assert proposed["proposed_mapping"]["columns"]["amount"] == "金额"
    assert proposed["proposed_mapping"]["columns"]["counterparty_name"] == "对方"
    assert proposed["row_count"] == 0

    row = _live_import(org, document.id)
    assert row is not None
    assert row.status == "proposed"
    assert _transactions(org, row.id) == []
    assert fake.calls
    assert all("deepseek" not in call["model"] for call in fake.calls)


def test_confirm_with_user_mapping_imports_unknown_format(seed: Any, make_client: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    csv = "日期,金额,对方,摘要\n2024.01.05,-100.00,甲公司,付款\n".encode()
    document = seed.document(org, project, content=csv, title="未知.csv", mime_type="text/csv")
    client = make_client(org, user_id=user)
    with FakeLLM.installed() as fake:
        fake.add(
            "map_columns",
            {"columns": {"txn_at": "日期", "amount": "金额", "counterparty_name": "对方"}},
        )
        proposed = _propose(client, project, document)

    response = client.post(
        f"/internal/vault/bank/imports/{proposed['import_id']}/confirm",
        json={
            "account": _account(ACCOUNT_A),
            "proposed_mapping": {
                "header_row": 1,
                "columns": {"txn_at": "日期", "amount": "金额", "counterparty_name": "对方"},
                "date_formats": ["%Y.%m.%d"],
            },
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "imported"
    assert body["row_count"] == 1


# --- AC3: balance breaks are flagged and rows are kept ------------------------------------------


def test_balance_breaks_are_flagged_not_dropped(seed: Any, make_client: Any, bank_files: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    document = seed.document(
        org,
        project,
        content=bank_files.cmb(
            [
                ["2024/1/1", "100", "1000", "甲", "6222", "a"],
                ["2024/1/2", "-50", "950", "甲", "6222", "b"],
                ["2024/1/3", "-10", "941", "甲", "6222", "c"],  # expected 940
                ["2024/1/4", "20", "962", "甲", "6222", "d"],  # expected 961
                ["2024/1/5", "-5", "956", "甲", "6222", "e"],  # expected 957
                ["2024/1/6", "1", "957", "甲", "6222", "f"],
            ]
        ),
    )
    client = make_client(org, user_id=user)
    proposed = _propose(client, project, document)
    imported = _confirm(client, uuid.UUID(proposed["import_id"]), ACCOUNT_A)

    assert imported["status"] == "imported"
    assert imported["row_count"] == 6
    assert imported["balance_breaks"] == 3
    rows = _transactions(org, uuid.UUID(imported["import_id"]))
    assert [txn.balance_ok for txn in rows] == [True, True, False, False, False, True]


# --- AC4: internal transfer pairing across two statements ---------------------------------------


def test_internal_transfer_is_paired_across_statements(seed: Any, make_client: Any, bank_files: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    statement_a = seed.document(
        org,
        project,
        content=bank_files.cmb(
            [["2024/1/5 09:00:00", "-10000.00", "40000.00", "乙公司", ACCOUNT_B, "内部转账"]]
        ),
        title="账户A流水.xlsx",
    )
    statement_b = seed.document(
        org,
        project,
        content=bank_files.cmb(
            [["2024/1/5 09:05:00", "10000.00", "60000.00", "甲公司", ACCOUNT_A, "内部转账"]]
        ),
        title="账户B流水.xlsx",
    )
    client = make_client(org, user_id=user)

    import_a = _propose(client, project, statement_a)
    imported_a = _confirm(client, uuid.UUID(import_a["import_id"]), ACCOUNT_A)
    import_b = _propose(client, project, statement_b)
    imported_b = _confirm(client, uuid.UUID(import_b["import_id"]), ACCOUNT_B)

    rows_a = _transactions(org, uuid.UUID(imported_a["import_id"]))
    rows_b = _transactions(org, uuid.UUID(imported_b["import_id"]))
    assert len(rows_a) == 1
    assert len(rows_b) == 1
    assert rows_a[0].paired_txn_id == rows_b[0].id
    assert rows_b[0].paired_txn_id == rows_a[0].id
    # PV-01 counts the pair once: only unpaired transactions feed the rule statistics
    unpaired = [txn for txn in [*rows_a, *rows_b] if txn.paired_txn_id is None]
    assert unpaired == []


# --- edge cases: re-import, invalid date (all-or-nothing), currency ------------------------------


def test_reimport_soft_deletes_previous_import(seed: Any, make_client: Any, bank_files: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    document = seed.document(
        org,
        project,
        content=bank_files.cmb([["2024/1/5", "100.00", "100.00", "甲", ACCOUNT_B, "货款"]]),
    )
    client = make_client(org, user_id=user)
    first = _propose(client, project, document)
    _confirm(client, uuid.UUID(first["import_id"]), ACCOUNT_A)
    assert len(_transactions(org, uuid.UUID(first["import_id"]))) == 1

    second = _propose(client, project, document)
    assert second["import_id"] != first["import_id"]
    assert second["status"] == "proposed"

    with session_scope(org) as session:
        imports = list(
            session.execute(select(BankImport).where(BankImport.document_id == document.id)).scalars()
        )
        live = [row for row in imports if row.is_deleted == 0]
        assert len(live) == 1
        assert live[0].id == uuid.UUID(second["import_id"])
        old_transactions = list(
            session.execute(
                select(BankTransaction).where(BankTransaction.import_id == uuid.UUID(first["import_id"]))
            ).scalars()
        )
    assert old_transactions
    assert all(txn.is_deleted == 1 for txn in old_transactions)


def test_invalid_date_rolls_back_the_whole_batch(seed: Any, make_client: Any, bank_files: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    document = seed.document(
        org,
        project,
        content=bank_files.cmb(
            [
                ["2024/1/5", "100.00", "100.00", "甲", ACCOUNT_B, "货款"],
                ["2024-13-45", "100.00", "200.00", "甲", ACCOUNT_B, "坏日期"],
            ]
        ),
    )
    client = make_client(org, user_id=user)
    proposed = _propose(client, project, document)

    response = client.post(
        f"/internal/vault/bank/imports/{proposed['import_id']}/confirm",
        json={"account": _account(ACCOUNT_A)},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "INVALID_BANK_MAPPING"
    assert any("row 4" in message for message in response.json()["errors"])

    row = _live_import(org, document.id)
    assert row is not None
    assert row.status == "failed"
    assert row.row_count == 0
    assert row.error
    assert "row 4" in row.error
    assert _transactions(org, row.id) == []  # no half batch


def test_confirm_requires_account_and_rejects_second_confirm(
    seed: Any, make_client: Any, bank_files: Any
) -> None:
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    document = seed.document(
        org,
        project,
        content=bank_files.cmb([["2024/1/5", "100.00", "100.00", "甲", ACCOUNT_B, "货款"]]),
    )
    client = make_client(org, user_id=user)
    proposed = _propose(client, project, document)

    missing = client.post(f"/internal/vault/bank/imports/{proposed['import_id']}/confirm", json={})
    assert missing.status_code == 422

    _confirm(client, uuid.UUID(proposed["import_id"]), ACCOUNT_A)
    again = client.post(
        f"/internal/vault/bank/imports/{proposed['import_id']}/confirm",
        json={"account": _account(ACCOUNT_A)},
    )
    assert again.status_code == 409
    assert again.json()["code"] == "INVALID_BANK_IMPORT_STATE"


# --- uploads (US-23): retention, batch, sha verification ----------------------------------------


def test_upload_batch_sets_retention_and_links_documents(
    seed: Any, make_client: Any, bank_files: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_vault.service import dispatch

    dispatched: list[dict[str, Any]] = []
    monkeypatch.setattr(
        dispatch,
        "dispatch_import_document",
        lambda **kwargs: dispatched.append(kwargs) or f"task-{len(dispatched)}",
    )
    org = seed.org()
    seed.settings(org, retention_days=30)
    project = seed.project(org)
    user = seed.user(org)
    first = bank_files.cmb([["2024/1/5", "100.00", "100.00", "甲", ACCOUNT_B, "货款"]])
    second = b"same-name-different-content"
    key_one = seed.storage.put(org, "uploads/a.xlsx", first)
    key_two = seed.storage.put(org, "uploads/b.csv", second)
    client = make_client(org, user_id=user)

    response = client.post(
        "/internal/vault/uploads",
        json={
            "project_id": str(project),
            "note": "第一批",
            "files": [
                {
                    "title": "流水.xlsx",
                    "object_key": key_one,
                    "sha256": hashlib.sha256(first).hexdigest(),
                    "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "doc_type": "bank_statement",
                },
                {
                    "title": "流水.xlsx",  # same title, different bytes -> a second document
                    "object_key": key_two,
                    "sha256": hashlib.sha256(second).hexdigest(),
                    "mime_type": "text/csv",
                    "doc_type": "bank_statement",
                },
            ],
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["task-1", "task-2"]
    assert len({item["sha256"] for item in body["files"]}) == 2

    expected_retention = datetime.datetime.now(datetime.UTC).date() + datetime.timedelta(days=30)
    with session_scope(org) as session:
        for item in body["files"]:
            document = session.get(Document, uuid.UUID(item["document_id"]))
            assert document is not None
            assert document.source == "upload"
            assert document.retention_until == expected_retention
            assert document.upload_batch_id == uuid.UUID(body["batch_id"])
            assert document.object_key.startswith("uploads/")
    batch = seed.batch_row(org, uuid.UUID(body["batch_id"]))
    assert batch is not None
    assert batch.status == "processing"
    assert batch.file_count == 2
    assert len(dispatched) == 2


def test_upload_rejects_sha_mismatch_and_writes_nothing(
    seed: Any, make_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_vault.service import dispatch

    monkeypatch.setattr(dispatch, "dispatch_import_document", lambda **kwargs: "should-not-run")
    org = seed.org()
    project = seed.project(org)
    user = seed.user(org)
    key = seed.storage.put(org, "uploads/tampered.xlsx", b"real-bytes")
    client = make_client(org, user_id=user)
    with session_scope(org) as session:
        before = session.execute(select(Document).where(Document.org_id == org)).scalars().all()
    assert before == []

    response = client.post(
        "/internal/vault/uploads",
        json={
            "project_id": str(project),
            "files": [
                {
                    "title": "流水.xlsx",
                    "object_key": key,
                    "sha256": "0" * 64,
                    "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "doc_type": "bank_statement",
                }
            ],
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_ERROR"
    with session_scope(org) as session:
        assert session.execute(select(Document).where(Document.org_id == org)).scalars().all() == []
