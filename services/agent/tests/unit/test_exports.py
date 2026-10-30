"""Unit tests for export assembly (T56, US-10 AC1–AC4, SC-7).

Database and MinIO are replaced by an in-memory repository / upload sink; the draft model is a
scripted fake.  No container and no network are needed.
"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from docx import Document

from nexus_agent.service import exports as export_service
from nexus_agent.service import manifest as manifest_service
from nexus_agent.templates import TEMPLATES
from nexus_common.auth import Principal
from nexus_common.errors import NexusError
from nexus_contracts.generated.internal import ExportBuildRequest

ORG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
PROJECT_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
EXPORT_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")
TEMPLATE_ID = uuid.UUID("44444444-4444-4444-4444-444444444444")
DOC_ID = uuid.UUID("55555555-5555-5555-5555-555555555555")


# --------------------------------------------------------------------------- fixtures


def _fact(kind: str, quote: str, **payload: object) -> export_service.FactView:
    return export_service.FactView(
        id=uuid.uuid4(),
        kind=kind,
        quote=quote,
        document_id=DOC_ID,
        page_start=10,
        page_end=10,
        payload=payload,
    )


def _facts() -> tuple[export_service.FactView, ...]:
    return (
        _fact(
            "shareholder",
            "发行人股东张三持有发行人35%的股权。",
            holder_name="张三",
            holder_type="natural_person",
            company_name="发行人",
            is_direct=True,
            ratio="0.35",
        ),
        _fact(
            "trust_or_platform",
            "发行人股权存在信托持股安排。",
            name="信托计划",
        ),
        _fact(
            "disclosed_related_party",
            "关联方甲公司为发行人控股股东控制的企业。",
            party_name="甲公司",
            party_type="company",
            relation_category="controlled_by_shareholder",
            relation_text="控股股东控制的企业",
        ),
        _fact(
            "top_customer",
            "报告期内甲公司为发行人第一大客户。",
            counterparty_name="甲公司",
            year=2025,
            amount="10000000",
            is_natural_person=False,
        ),
        _fact(
            "top_supplier",
            "报告期内乙公司为发行人第一大供应商。",
            counterparty_name="乙公司",
            year=2025,
            amount="8000000",
            is_natural_person=False,
        ),
        _fact(
            "related_transaction",
            "报告期内发行人与甲公司发生关联交易。",
            counterparty_name="甲公司",
            transaction_type="销售",
            year=2025,
        ),
        _fact(
            "visit_record",
            "2026年1月5日走访了甲公司。",
            visited_on="2026-01-05",
            interviewee_name="王五",
            org_name="甲公司",
        ),
        _fact(
            "contract_term",
            "发行人与甲公司签订销售合同。",
            counterparty_name="甲公司",
            subject="产品销售",
        ),
        _fact(
            "confirmation",
            "银行回函确认余额一致。",
            confirmee_name="某银行",
            confirmation_type="bank",
            reply_status="confirmed",
        ),
        _fact(
            "officer",
            "李四担任发行人董事。",
            person_name="李四",
            company_name="发行人",
            positions=["director"],
            position_text="董事",
        ),
        _fact(
            "concert_party",
            "王五与赵六签署一致行动协议。",
            parties=["王五", "赵六"],
        ),
        _fact(
            "voting_proxy",
            "表决权委托给甲公司行使。",
            grantor="张三",
            grantee="甲公司",
        ),
    )


def _confirmed_flags() -> tuple[export_service.FlagView, ...]:
    flags = []
    for index in range(1, 7):
        flags.append(
            export_service.FlagView(
                id=uuid.uuid4(),
                rule_id="CN-02",
                rule_version="1.0.0",
                severity="high",
                sac_refs=(f"5-12-14-{index}",),
                review_status="confirmed",
                review_reason="复核确认存在关联",
                degraded_level=1,
                summary="甲公司 → 发行人",
            )
        )
    return tuple(flags)


def _context(**overrides: object) -> export_service.BuildContext:
    base: dict[str, object] = {
        "confirmed_flags": _confirmed_flags(),
        "dismissed_flags": (),
        "facts": _facts(),
        "available": frozenset(
            {
                export_service.BANK,
                export_service.CONTRACTS,
                export_service.VISITS,
                export_service.CONFIRMATIONS,
            }
        ),
        "rule_set_versions": {"cn_ipo": "1.1.0", "cn_private": "1.0.0"},
        "degraded_level": 0,
    }
    base.update(overrides)
    return export_service.BuildContext(**base)  # type: ignore[arg-type]


class FakeRepository:
    def __init__(self, context: export_service.BuildContext | None = None) -> None:
        self.context = context
        self.items: list[dict] = []
        self.finished: dict | None = None
        self.failures: list[str] = []

    def load_context(self, org_id: uuid.UUID, project_id: uuid.UUID) -> export_service.BuildContext:
        if self.context is None:
            raise AssertionError("tests pass an explicit BuildContext or set fake.context")
        return self.context

    def save_items(self, **kwargs: object) -> None:
        self.items = list(kwargs["items"])  # type: ignore[arg-type]

    def finish(self, **kwargs: object) -> None:
        self.finished = dict(kwargs)

    def fail(self, **kwargs: object) -> None:
        self.failures.append(str(kwargs["error"]))


def _project(**overrides: object) -> SimpleNamespace:
    values = {
        "id": PROJECT_ID,
        "org_id": ORG_ID,
        "title": "甲公司 IPO 尽调项目",
        "scenario": "cn_ipo",
        "status": "reviewing",
        "degraded_level": 0,
        "updated_by": "user:reviewer",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _export(**overrides: object) -> SimpleNamespace:
    values = {
        "id": EXPORT_ID,
        "project_id": PROJECT_ID,
        "status": "pending",
        "degraded_level": 0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _scripted_completion(payload: dict) -> dict:
    """A deterministic draft model: one sentence citing the first allowed fact."""
    facts = payload["facts"]
    code = payload["item"]["code"]
    if not facts:
        return {"sentences": []}
    fact = facts[0]
    return {
        "sentences": [
            {
                "text": f"{code} 的核查说明。",
                "citations": [{"fact_id": fact["fact_id"], "quote": fact["quote"]}],
            }
        ]
    }


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> dict:
    uploaded: dict[str, object] = {}

    def fake_put(bucket: str, key: str, data: bytes) -> None:
        uploaded.update(bucket=bucket, key=key, data=data)

    def fake_completion(**kwargs: object) -> dict:
        payload = json.loads(kwargs["messages"][-1]["content"])  # type: ignore[index]
        return _scripted_completion(payload)

    monkeypatch.setattr(export_service, "_put_object", fake_put)
    monkeypatch.setattr(export_service, "_draft_completion", fake_completion)
    return {"uploaded": uploaded, "repository": FakeRepository()}


def _run(ctx: export_service.BuildContext, harness: dict, **project_overrides: object) -> dict:
    export_overrides = dict(project_overrides.pop("_export", {}))  # type: ignore[arg-type]
    return export_service.build_export(
        _project(**project_overrides),
        _export(**export_overrides),
        TEMPLATES["sac_ipo"],
        context=ctx,
        repository=harness["repository"],
        org_id=ORG_ID,
        actor="user:reviewer",
    )


def _zip_members(data: bytes) -> dict[str, bytes]:
    with ZipFile(BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _docx_text(data: bytes) -> str:
    document = Document(BytesIO(data))
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text for cell in row.cells))
    return "\n".join(parts)


# --------------------------------------------------------------------------- AC1


def test_all_5_12_items_present(harness: dict) -> None:
    result = _run(_context(), harness)

    codes = {item.code for item in TEMPLATES["sac_ipo"].items}
    saved = [item["code"] for item in harness["repository"].items]
    assert set(saved) == codes
    assert len(saved) == len(codes)  # no duplicate rows

    members = _zip_members(harness["uploaded"]["data"])  # type: ignore[arg-type]
    assert "00_目录.docx" in members
    assert "manifest.json" in members
    assert any(name.startswith("evidence/") for name in members)

    required = {"5-12-1-1", "5-12-1-2", "5-12-14"}
    required |= {f"5-12-14-{index}" for index in range(1, 7)}
    for code in required:
        assert any(name.startswith(f"{code}_") for name in members), code

    manifest = harness["repository"].finished["manifest"]  # type: ignore[index]
    assert {entry["path"] for entry in manifest["files"]} == set(members) - {"manifest.json"}
    assert result.status == "awaiting_approval"
    assert result.item_counts["generated"] == len(codes)
    assert harness["uploaded"]["bucket"] == f"exports-{ORG_ID}"  # type: ignore[index]


def test_manifest_items_include_status_and_paths(harness: dict) -> None:
    _run(_context(), harness)
    manifest = harness["repository"].finished["manifest"]  # type: ignore[index]
    items = {item["code"]: item for item in manifest["items"]}
    assert items["5-12-14-1"]["status"] == "generated"
    assert items["5-12-14-1"]["object_key"].startswith("5-12-14-1_")
    assert manifest["rule_set_versions"] == {"cn_ipo": "1.1.0", "cn_private": "1.0.0"}


# --------------------------------------------------------------------------- AC2


def test_manual_required_has_reason(harness: dict) -> None:
    # Bank statements are optional (no-ops -> not_applicable); contracts are still a real gap.
    ctx = _context(available=frozenset({export_service.VISITS, export_service.CONFIRMATIONS}))
    _run(ctx, harness)

    items = {item["code"]: item for item in harness["repository"].items}
    assert items["3-8-3"]["status"] == "not_applicable"
    assert "未提供银行流水" in items["3-8-3"]["reason"]
    assert items["3-8-3"]["object_key"] is None
    assert items["5-12-6-1"]["status"] == "manual_required"
    assert "需上传合同" in items["5-12-6-1"]["reason"]

    members = _zip_members(harness["uploaded"]["data"])  # type: ignore[arg-type]
    assert not any(name.startswith("3-8-3_") for name in members)
    catalogue = _docx_text(members["00_目录.docx"])
    assert "3-8-3" in catalogue
    assert "银行流水核查——发行人及关联方资金往来" in catalogue
    assert "未提供银行流水" in catalogue


# --------------------------------------------------------------------------- AC3


def test_manifest_verify_detects_tamper(harness: dict) -> None:
    _run(_context(), harness)
    data = harness["uploaded"]["data"]  # type: ignore[assignment]
    manifest = harness["repository"].finished["manifest"]  # type: ignore[index]

    assert manifest_service.verify_manifest(data, manifest) == []

    members = _zip_members(data)
    target = next(name for name in members if name.startswith("5-12-1-1_"))
    members[target] = members[target] + b"tampered"
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)

    assert manifest_service.verify_manifest(buffer.getvalue(), manifest) == [target]


def test_manifest_verify_detects_manifest_tamper(harness: dict) -> None:
    _run(_context(), harness)
    data = harness["uploaded"]["data"]  # type: ignore[assignment]
    manifest = harness["repository"].finished["manifest"]  # type: ignore[index]
    members = _zip_members(data)
    members["manifest.json"] = b'{"tampered":true}'
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    assert "manifest.json" in manifest_service.verify_manifest(buffer.getvalue(), manifest)


# --------------------------------------------------------------------------- AC4


def test_unverified_sentence_dropped(harness: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_completion(**kwargs: object) -> dict:
        payload = json.loads(kwargs["messages"][-1]["content"])  # type: ignore[index]
        if payload["item"]["code"] != "5-12-14-1":
            return _scripted_completion(payload)
        fact = payload["facts"][0]
        return {
            "sentences": [
                {
                    "text": "第一句与原文一致，应保留。",
                    "citations": [{"fact_id": fact["fact_id"], "quote": fact["quote"]}],
                },
                {
                    "text": "第二句引用了原文中不存在的内容，应删除。",
                    "citations": [{"fact_id": fact["fact_id"], "quote": "原文中不存在的内容"}],
                },
                {
                    "text": "第三句与原文一致，也应保留。",
                    "citations": [{"fact_id": fact["fact_id"], "quote": fact["quote"]}],
                },
            ]
        }

    monkeypatch.setattr(export_service, "_draft_completion", fake_completion)
    result = _run(_context(), harness)
    assert result.dropped_sentences == 1

    members = _zip_members(harness["uploaded"]["data"])  # type: ignore[arg-type]
    target = next(name for name in members if name.startswith("5-12-14-1_"))
    text = _docx_text(members[target])
    assert "第一句与原文一致" in text
    assert "第三句与原文一致" in text
    assert "第二句引用了原文中不存在的内容" not in text


# --------------------------------------------------------------------------- edge cases


def test_no_flags_writes_not_found_text(harness: dict) -> None:
    dismissed = tuple(
        export_service.FlagView(
            id=uuid.uuid4(),
            rule_id="CN-02",
            sac_refs=(f"5-12-14-{index}",),
            review_status="dismissed",
            review_reason=f"复核理由{index}：经核查不存在未披露关联关系",
        )
        for index in range(1, 7)
    )
    _run(_context(confirmed_flags=(), dismissed_flags=dismissed), harness)

    members = _zip_members(harness["uploaded"]["data"])  # type: ignore[arg-type]
    for code in {"5-12-14", *(f"5-12-14-{index}" for index in range(1, 7))}:
        target = next(name for name in members if name.startswith(f"{code}_"))
        text = _docx_text(members[target])
        assert export_service.NOT_FOUND_TEXT in text
        if code != "5-12-14":
            index = code.rsplit("-", 1)[1]
            assert f"复核理由{index}" in text

    items = {item["code"]: item for item in harness["repository"].items}
    assert all(items[f"5-12-14-{index}"]["status"] == "generated" for index in range(1, 7))


def test_degraded_level_takes_max(harness: dict) -> None:
    flags = tuple(
        export_service.FlagView(
            id=uuid.uuid4(),
            rule_id="CN-02",
            sac_refs=(f"5-12-14-{index}",),
            review_status="confirmed",
            degraded_level=1,
        )
        for index in range(1, 7)
    )
    ctx = _context(confirmed_flags=flags, degraded_level=2)
    result = _run(ctx, harness, degraded_level=1, _export={"degraded_level": 3})

    manifest = harness["repository"].finished["manifest"]  # type: ignore[index]
    assert manifest["degraded_level"] == 3
    assert harness["repository"].finished["degraded_level"] == 3  # type: ignore[index]
    assert result.item_counts


def test_private_draft_local_unavailable_marks_export_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def unavailable(**kwargs: object) -> dict:
        captured.update(kwargs)
        raise NexusError("LOCAL_MODEL_UNAVAILABLE", "local model is not running")

    repository = FakeRepository(context=_context())
    monkeypatch.setattr(export_service, "_draft_completion", unavailable)
    monkeypatch.setattr(
        export_service,
        "_load_request",
        lambda principal, project_id, req: SimpleNamespace(
            project=_project(),
            export=_export(status="building"),
            asset=TEMPLATES["sac_ipo"],
            template_version=1,
            cleanup=None,
        ),
    )

    @contextmanager
    def fake_lock(project_id: uuid.UUID):
        yield True

    monkeypatch.setattr(export_service, "_export_lock", fake_lock)
    principal = Principal(
        user_id=uuid.uuid4(),
        org_id=ORG_ID,
        org_code="ORG",
        roles=frozenset({"reviewer"}),
        actor="svc:gateway",
    )
    result = export_service.build_export_request(
        principal,
        PROJECT_ID,
        ExportBuildRequest(export_id=EXPORT_ID, template_id=TEMPLATE_ID),
        repository=repository,
    )

    assert result.status == "failed"
    assert result.error == "LOCAL_MODEL_UNAVAILABLE"
    assert repository.failures == ["LOCAL_MODEL_UNAVAILABLE"]
    # complete_json derives public/private from these ids: private documents force the local route.
    assert DOC_ID in captured["source_document_ids"]  # type: ignore[operator]


def test_concurrent_build_conflicts(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def busy_lock(project_id: uuid.UUID):
        yield False

    monkeypatch.setattr(export_service, "_export_lock", busy_lock)
    principal = Principal(
        user_id=uuid.uuid4(),
        org_id=ORG_ID,
        org_code="ORG",
        roles=frozenset({"reviewer"}),
        actor="svc:gateway",
    )
    with pytest.raises(NexusError) as caught:
        export_service.build_export_request(
            principal,
            PROJECT_ID,
            ExportBuildRequest(export_id=EXPORT_ID, template_id=TEMPLATE_ID),
            repository=FakeRepository(),
        )
    assert caught.value.code == "PIPELINE_RUNNING"
    assert caught.value.status == 409


def test_kyb_export_renders_real_owners_and_warns_about_unverified_completeness(
    harness: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(export_service.degrade, "current_level", lambda *_: 0)
    monkeypatch.setattr(export_service.degrade, "noted_level", lambda: 0)
    run_id = uuid.uuid4()
    owner = export_service.UboOwnerView(
        person_name="受益人张三",
        ratio="0.350000",
        control_type="equity_25",
        path=({"rel_type": "HOLDS", "edge_key": "a" * 64, "ratio": "0.35"},),
        incomplete=True,
    )
    result = export_service.build_export(
        _project(scenario="kyb"),
        _export(),
        TEMPLATES["kyb_ubo"],
        context=export_service.BuildContext(
            ubo_owners=(owner,), ubo_rule_run_id=run_id, ubo_cycles_truncated=True
        ),
        repository=harness["repository"],
        org_id=ORG_ID,
        actor="user:reviewer",
    )
    items = {item["code"]: item for item in result.items}
    assert items["ubo-owners"]["status"] == "generated"
    assert items["ubo-conclusion"]["status"] == "manual_required"
    assert items["ubo-fallback"]["status"] == "manual_required"
    files = _zip_members(harness["uploaded"]["data"])
    body = _docx_text(files[items["ubo-owners"]["object_key"]])
    for expected in (
        "受益人张三",
        "35.000000%",
        "持股达到阈值",
        "HOLDS",
        "待客户提供",
        "不完整",
        "存在环形持股，比例为近似值",
        str(run_id),
    ):
        assert expected in body
    assert "经核查未发现" not in body


def test_kyb_export_with_no_owners_does_not_claim_no_findings(
    harness: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(export_service.degrade, "current_level", lambda *_: 0)
    monkeypatch.setattr(export_service.degrade, "noted_level", lambda: 0)
    result = export_service.build_export(
        _project(scenario="kyb"),
        _export(),
        TEMPLATES["kyb_ubo"],
        context=export_service.BuildContext(),
        repository=harness["repository"],
        org_id=ORG_ID,
        actor="user:reviewer",
    )
    items = {item["code"]: item for item in result.items}
    assert all(
        items[code]["status"] == "manual_required"
        for code in ("ubo-owners", "ubo-fallback", "ubo-conclusion")
    )
    files = _zip_members(harness["uploaded"]["data"])
    assert "经核查未发现" not in _docx_text(files["00_目录.docx"])


def test_narrative_batches_facts_so_the_json_never_truncates(monkeypatch: pytest.MonkeyPatch) -> None:
    """A single 50-fact call overflowed the output budget; sentences are requested in 20-fact batches."""
    batch_sizes: list[int] = []

    def fake_completion(**kwargs: object) -> dict:
        payload = json.loads(kwargs["messages"][-1]["content"])  # type: ignore[index]
        batch_sizes.append(len(payload["facts"]))
        return {"sentences": []}

    monkeypatch.setattr(export_service, "_draft_completion", fake_completion)
    item = SimpleNamespace(code="5-12-1", title="关联方清单", source="prospectus")
    facts = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind="shareholder",
            quote=f"第{i}条原文",
            page_start=i,
            document_id=uuid.uuid4(),
            payload={"holder_name": f"股东{i}"},
        )
        for i in range(45)
    ]

    body, dropped, citations = export_service._narrative(item, (), facts, ORG_ID)

    assert batch_sizes == [20, 20, 5]
    assert (body, dropped, citations) == ("", 0, [])


def test_sentences_are_joined_without_doubling_the_period() -> None:
    fact = SimpleNamespace(
        id=uuid.uuid4(),
        quote="甲方持有发行人 30% 股份",
        document_id=uuid.uuid4(),
        page_start=3,
        page_end=3,
    )
    result = {
        "sentences": [
            {
                "text": "第一句。",
                "citations": [{"fact_id": str(fact.id), "quote": "甲方持有发行人 30% 股份"}],
            },
            {
                "text": "第二句。",
                "citations": [{"fact_id": str(fact.id), "quote": "甲方持有发行人 30% 股份"}],
            },
        ]
    }
    body, dropped, _ = export_service._verify_sentences(result, {str(fact.id): fact})
    assert body == "第一句。第二句。"
    assert dropped == 0


def test_dispatch_enqueues_the_draft_task_and_returns_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    """Creating an export must not build it inside the HTTP request (minutes of DeepSeek calls)."""
    from nexus_agent import tasks as agent_tasks

    calls: list[dict] = []
    monkeypatch.setattr(agent_tasks.draft_export, "delay", lambda **kwargs: calls.append(kwargs))
    loaded = SimpleNamespace(project=SimpleNamespace(id=PROJECT_ID, current_run_no=3))
    monkeypatch.setattr(export_service, "_load_request", lambda *args, **kwargs: loaded)
    principal = Principal(
        user_id=None,
        org_id=ORG_ID,
        org_code="",
        roles=frozenset(),
        group_codes=frozenset(),
        actor="user:reviewer",
    )
    request = ExportBuildRequest(export_id=EXPORT_ID, template_id=TEMPLATE_ID)

    result = export_service.dispatch_export_request(principal, PROJECT_ID, request)

    assert result.status == "building"
    assert calls == [
        {
            "org_id": str(ORG_ID),
            "actor": "user:reviewer",
            "project_id": str(PROJECT_ID),
            "export_id": str(EXPORT_ID),
            "run_no": 3,
            "trace_id": "",
        }
    ]


def test_bank_items_are_optional_but_other_missing_evidence_is_manual() -> None:
    """Bank statements are optional extra evidence: without them the item is not applicable."""
    context = _context(available=frozenset())
    bank = SimpleNamespace(code="3-8-3", source="manual", title="银行流水核查——发行人及关联方资金往来")
    contracts = SimpleNamespace(code="5-12-6-1", source="manual", title="关联方合同核查")

    assert export_service._build_item(bank, context, ORG_ID).status == "not_applicable"
    assert export_service._build_item(contracts, context, ORG_ID).status == "manual_required"
