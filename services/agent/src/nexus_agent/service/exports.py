"""Bottom-working-paper export assembly (US-10, SC-7).

``build_export`` renders one catalogue item at a time:

* tables, relationship graphs and the catalogue itself are produced by this module (never by the
  LLM, spec §15);
* narrative bodies come from ``complete_json(purpose="draft")`` and may only use confirmed flags
  and verified facts;
* every sentence is re-verified verbatim against the fact it cites — sentences that fail are
  dropped and counted in ``dropped_sentences`` (US-10 AC2);
* every catalogue item of the template gets exactly one ``export_items`` row: ``generated``,
  ``manual_required`` or ``not_applicable`` (US-10 AC1, SC-7);
* the package is zipped with ``manifest.json`` and uploaded to ``exports-<org_id>``.

The database access lives in :class:`SqlExportRepository`; tests inject a fake repository and a
fake ``_draft_completion`` (same pattern as ``dispatch_run`` in ``service/runs.py``).
"""

from __future__ import annotations

import json
import re
import tempfile
import unicodedata
import uuid
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document
from loguru import logger
from sqlalchemy import func, select, update

from nexus_agent.service import manifest as manifest_service
from nexus_agent.service import screening
from nexus_agent.templates import TemplateAsset, get_templates
from nexus_agent.templates.docx_utils import extract_placeholders
from nexus_agent.templates.mapping import load_mapping
from nexus_agent.templates.render import render_docx
from nexus_common import degrade, storage
from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.llm import complete_json
from nexus_common.locks import redis_lock
from nexus_common.models import (
    BankTransaction,
    DdTemplate,
    Entity,
    Export,
    ExportItem,
    Fact,
    Flag,
    Project,
    ProjectDocument,
    Review,
    RuleRun,
    RuleSet,
    UboResult,
)
from nexus_common.ubo_status import (
    PENDING_PRIVATE_REVIEW,
    latest_project_run,
    private_documents_ready,
    private_evidence_newer,
    ubo_result_is_current,
)

NOT_FOUND_TEXT = "经核查未发现"
"""Text written when review dismissed every flag (UC-1 E5, spec §7 boundary 11)."""

BANK = "bank_statements"
CONTRACTS = "contracts"
VISITS = "visit_records"
CONFIRMATIONS = "confirmations"

REQUIRED_DATA: dict[str, tuple[str, str]] = {
    "2-2-11-3": (BANK, "需上传银行流水后核查资金往来"),
    "2-3-7-3": (BANK, "需上传银行流水后核查客户与供应商重叠及资金往来"),
    "3-8-2": (CONFIRMATIONS, "需上传银行函证后核查"),
    "3-8-3": (BANK, "需上传银行流水后核查发行人及关联方资金往来"),
    "3-8-4": (BANK, "需上传银行流水后核查异常大额资金流转"),
    "3-8-8": (BANK, "需上传银行流水后核查个人账户收付货款"),
    "5-12-1-3": (VISITS, "需上传走访记录后核查"),
    "5-12-6-1": (CONTRACTS, "需上传合同后核查商业条款"),
    "5-12-6-4": (BANK, "需上传银行流水后核查关联方资金往来"),
    "5-12-14-2": (BANK, "需上传银行流水后核查临近资产负债表日的大额低频交易"),
    "5-12-14-3": (CONTRACTS, "需上传合同后核查商业条款偏离"),
    "2-2-12-6": (VISITS, "需上传走访及函证记录后核查"),
}

#: Which verified fact kinds feed each catalogue item.  Rule-only sections that are not listed here
#: still get a narrative when a confirmed flag points at them.
FACT_KINDS_BY_CODE: dict[str, frozenset[str]] = {
    "1-1-4": frozenset({"trust_or_platform", "shareholder"}),
    "1-6-1": frozenset({"shareholder"}),
    "1-6-2": frozenset({"shareholder"}),
    "1-6-5": frozenset({"shareholder", "concert_party"}),
    "1-6-8": frozenset({"shareholder"}),
    "1-6-9": frozenset({"concert_party", "voting_proxy"}),
    "2-2-6-5": frozenset({"top_customer", "top_supplier"}),
    "2-2-12-6": frozenset({"visit_record", "confirmation"}),
    "2-3-4-5": frozenset({"top_customer", "top_supplier", "related_transaction"}),
    "3-8-2": frozenset({"confirmation"}),
    "5-12-1-1": frozenset({"disclosed_related_party", "shareholder"}),
    "5-12-1-2": frozenset({"disclosed_related_party"}),
    "5-12-1-3": frozenset({"visit_record"}),
    "5-12-4": frozenset({"officer"}),
    "5-12-6-1": frozenset({"contract_term"}),
    "5-12-13": frozenset({"disclosed_related_party", "related_transaction"}),
    "5-12-14-1": frozenset({"top_customer", "top_supplier"}),
    "5-12-14-2": frozenset({"related_transaction"}),
    "5-12-14-3": frozenset({"contract_term"}),
    "5-12-14-4": frozenset({"top_customer", "top_supplier"}),
    "5-12-14-5": frozenset({"top_customer", "top_supplier"}),
    "5-12-14-6": frozenset({"related_transaction"}),
}

STATUS_LABELS = {
    "generated": "已生成",
    "manual_required": "需人工补充",
    "not_applicable": "不适用",
    "failed": "生成失败",
}

NARRATIVE_PROMPT_VERSION = "draft-narrative-v1"
_PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "draft" / "narrative.md"

NARRATIVE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["sentences"],
    "properties": {
        "sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text", "citations"],
                "properties": {
                    "text": {"type": "string"},
                    "citations": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["fact_id", "quote"],
                            "properties": {
                                "fact_id": {"type": "string"},
                                "quote": {"type": "string"},
                            },
                        },
                    },
                },
            },
        }
    },
}

#: Facts are sent to the model in bounded batches; a catalogue item never needs the whole project.
MAX_FACTS_PER_ITEM = 50

#: One narrative call handles at most this many facts. A single call with ~50 facts overflowed the
#: 4k output budget (the JSON got truncated mid-array), so the sentences are requested in batches and
#: merged before citation verification. 20 short sentences plus citations fit comfortably in 4k.
NARRATIVE_FACTS_PER_CALL = 20


# --------------------------------------------------------------------------- view models


@dataclass(frozen=True)
class FlagView:
    """One red flag as the exporter sees it (only ``confirmed``/``dismissed`` matter)."""

    id: uuid.UUID
    rule_id: str
    rule_version: str = ""
    severity: str = "info"
    outcome: str = "hit"
    sac_refs: tuple[str, ...] = ()
    review_status: str = "open"
    review_reason: str | None = None
    degraded_level: int = 0
    summary: str = ""


@dataclass(frozen=True)
class FactView:
    """One verified fact (only ``verified``/``verified_fuzzy`` reach this view)."""

    id: uuid.UUID
    kind: str
    quote: str
    document_id: uuid.UUID
    page_start: int = 1
    page_end: int = 1
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class UboOwnerView:
    person_name: str
    ratio: str
    control_type: str
    path: tuple[Mapping[str, Any], ...] = ()
    incomplete: bool = True
    missing_note: str | None = None


@dataclass(frozen=True)
class BuildContext:
    """Everything the renderer may use for one export."""

    ubo_owners: tuple[UboOwnerView, ...] = ()
    ubo_rule_run_id: uuid.UUID | None = None
    ubo_cycles_truncated: bool = False
    confirmed_flags: tuple[FlagView, ...] = ()
    dismissed_flags: tuple[FlagView, ...] = ()
    facts: tuple[FactView, ...] = ()
    available: frozenset[str] = frozenset()
    #: Rule ids whose latest run reported data_insufficient (never render those as "未发现").
    insufficient_rules: frozenset[str] = frozenset()
    rule_set_versions: Mapping[str, str] = field(default_factory=dict)
    degraded_level: int = 0


@dataclass(frozen=True)
class BuildResult:
    status: str
    item_counts: dict[str, int]
    manifest_sha256: str
    dropped_sentences: int
    object_key: str
    items: list[dict[str, Any]]


@dataclass(frozen=True)
class _Outcome:
    status: str
    body: str
    reason: str | None = None
    rows: list[dict[str, str]] = field(default_factory=list)
    image: bytes | None = None
    citations: list[dict[str, Any]] = field(default_factory=list)
    dropped_sentences: int = 0


class ExportRepository(Protocol):
    """Persistence port for export assembly."""

    def save_items(
        self,
        *,
        org_id: uuid.UUID,
        export_id: uuid.UUID,
        project_id: uuid.UUID,
        actor: str,
        items: list[dict[str, Any]],
    ) -> None: ...

    def finish(
        self,
        *,
        org_id: uuid.UUID,
        export_id: uuid.UUID,
        actor: str,
        object_key: str,
        manifest: dict[str, Any],
        manifest_sha256: str,
        item_counts: dict[str, int],
        degraded_level: int,
        template_version: int,
    ) -> None: ...

    def fail(self, *, org_id: uuid.UUID, export_id: uuid.UUID, actor: str, error: str) -> None: ...


# --------------------------------------------------------------------------- injectable calls


def _draft_completion(
    *,
    messages: list[dict[str, str]],
    schema: dict[str, Any],
    source_document_ids: list[uuid.UUID],
    org_id: uuid.UUID | None,
) -> dict[str, Any]:
    """One ``purpose="draft"`` call (tests replace this function)."""
    return complete_json(
        "draft",
        messages,
        schema,
        source_document_ids=source_document_ids,
        org_id=org_id,
        prompt_version=NARRATIVE_PROMPT_VERSION,
    )


def _put_object(bucket: str, key: str, data: bytes) -> None:
    """Upload the zip (tests replace this function)."""
    storage.put_object(bucket, key, data, "application/zip", sha256=manifest_service.sha256_bytes(data))


@contextmanager
def _export_lock(project_id: uuid.UUID) -> Any:
    """Process-wide build lock per project; a second concurrent build gets PIPELINE_RUNNING."""
    with redis_lock(f"export-build:{project_id}", ttl_s=1800, blocking=False) as acquired:
        yield acquired


# --------------------------------------------------------------------------- assembly


def build_export(
    project: Any,
    export: Any,
    template: TemplateAsset,
    *,
    context: BuildContext | None = None,
    repository: ExportRepository | None = None,
    org_id: uuid.UUID | None = None,
    actor: str | None = None,
    template_version: int = 1,
    generated_at: datetime | None = None,
) -> BuildResult:
    """Assemble, upload and record one export package.

    ``context`` defaults to the SQL loader; tests pass a ``BuildContext`` directly.
    """
    org = org_id or uuid.UUID(str(project.org_id))
    writer = actor or str(getattr(project, "updated_by", "") or "svc:agent")
    repo = repository or SqlExportRepository()
    ctx = context if context is not None else repo.load_context(org, uuid.UUID(str(project.id)))  # type: ignore[attr-defined]

    dropped_sentences = 0
    outcomes: dict[str, _Outcome] = {}
    ordered = sorted(template.items, key=lambda item: (item.sort_order, item.code))

    # 5-12-14 is the six-sub-item wrapper: its table needs the sub-item outcomes first.
    for item in ordered:
        if item.code == "5-12-14":
            continue
        outcomes[item.code] = _build_item(item, ctx, org)
        dropped_sentences += outcomes[item.code].dropped_sentences

    for item in ordered:
        if item.code == "5-12-14":
            outcomes[item.code] = _build_parent_item(item, ctx, outcomes)

    files: list[tuple[str, bytes]] = []
    items_payload: list[dict[str, Any]] = []
    evidence_lines: list[str] = []

    catalogue_context: dict[str, Any] = {
        "project": {"title": str(getattr(project, "title", ""))},
        "manifest": {"template_version": str(template_version)},
        "item": {},
    }

    for item in ordered:
        outcome = outcomes[item.code]
        object_key: str | None = None
        sha: str | None = None
        if outcome.status == "generated":
            data, extension = _item_file(item, outcome, ctx)
            object_key = f"{_file_stem(item)}{extension}"
            sha = manifest_service.sha256_bytes(data)
            files.append((object_key, data))
            for citation in outcome.citations:
                evidence_lines.append(
                    " | ".join(
                        [
                            item.code,
                            str(citation.get("fact_id", "")),
                            str(citation.get("document_id", "")),
                            f"第{citation.get('page_start', '')}页",
                            str(citation.get("quote", "")),
                        ]
                    )
                )
        items_payload.append(
            {
                "code": item.code,
                "title": item.title,
                "status": outcome.status,
                "reason": outcome.reason,
                "object_key": object_key,
                "sha256": sha,
                "sort_order": item.sort_order,
            }
        )
        catalogue_context["item"][item.code] = {
            "body": outcome.body,
            "status": STATUS_LABELS.get(outcome.status, outcome.status),
            "reason": outcome.reason or "",
            "rows": outcome.rows,
        }

    catalogue = render_docx(template, catalogue_context)
    files.insert(0, ("00_目录.docx", catalogue))
    evidence = _evidence_index(evidence_lines)
    files.append(("evidence/00_引用索引.txt", evidence))
    relation = outcomes.get("5-12-1-1")
    if relation is not None and relation.image is not None:
        files.append(("evidence/5-12-1-1_关系图.png", relation.image))

    item_counts = _count_statuses(items_payload)
    # Recompute after the narrative calls: a provider fallback during drafting raises the level
    # (US-15 AC2/degrade.note) and the export must record the highest level of this build.
    degraded = _degraded_level(project, export, ctx)
    generated_manifest = manifest_service.build_manifest(
        files=[manifest_service.file_entry(path, data) for path, data in files],
        items=items_payload,
        template_code=template.code,
        template_version=template_version,
        rule_set_versions=ctx.rule_set_versions,
        degraded_level=degraded,
        generated_at=generated_at,
        dropped_sentences=dropped_sentences,
    )
    manifest_sha256 = manifest_service.hash_manifest(generated_manifest)
    stored_manifest = {**generated_manifest, "manifest_sha256": manifest_sha256}
    zip_bytes = _zip(files, generated_manifest)

    export_id = uuid.UUID(str(export.id))
    project_id = uuid.UUID(str(project.id))
    key = f"{project_id}/{export_id}.zip"
    _put_object(storage.exports_bucket(org), key, zip_bytes)

    repo.save_items(
        org_id=org,
        export_id=export_id,
        project_id=project_id,
        actor=writer,
        items=items_payload,
    )
    repo.finish(
        org_id=org,
        export_id=export_id,
        actor=writer,
        object_key=key,
        manifest=stored_manifest,
        manifest_sha256=manifest_sha256,
        item_counts=item_counts,
        degraded_level=degraded,
        template_version=template_version,
    )
    logger.info(
        "export {} built: {} items, {} dropped sentences, degraded L{}",
        export_id,
        len(items_payload),
        dropped_sentences,
        degraded,
    )
    return BuildResult(
        status="awaiting_approval",
        item_counts=item_counts,
        manifest_sha256=manifest_sha256,
        dropped_sentences=dropped_sentences,
        object_key=key,
        items=items_payload,
    )


def _build_item(item: Any, ctx: BuildContext, org_id: uuid.UUID) -> _Outcome:
    if item.code.startswith("ubo-"):
        return _build_ubo_item(item, ctx)
    required = REQUIRED_DATA.get(item.code)
    if required is not None and required[0] not in ctx.available:
        if required[0] == BANK:
            # Bank statements are optional evidence in practice; without them the catalogue item is
            # not applicable rather than a gap the analyst must fill.
            return _Outcome(
                status="not_applicable",
                body="",
                reason="本项目未提供银行流水（可选资料），该项不适用",
            )
        return _Outcome(status="manual_required", body="", reason=required[1])

    if item.source == "manual":
        return _Outcome(status="manual_required", body="", reason=f"需人工补充：{item.title}")
    if item.source == "screening":
        return _build_screening_item(item, ctx)

    confirmed = _item_flags(item, ctx.confirmed_flags)
    if item.rules:
        # Rule-bound (KYC) items report hits only; data_insufficient is handled as a gap below.
        confirmed = tuple(flag for flag in confirmed if flag.outcome != "data_insufficient")
    facts = _item_facts(item, ctx.facts)

    if confirmed:
        body, dropped, citations = _narrative(item, confirmed, facts, org_id)
        if not body:
            body = _flag_summary(confirmed)
        return _Outcome(
            status="generated",
            body=body,
            rows=_table_rows(item, ctx),
            image=_relationship_png(item, facts),
            citations=citations,
            dropped_sentences=dropped,
        )

    if item.source == "rule":
        if item.rules and not _rules_ran(item, ctx):
            # Rules the project never ran (e.g. KYB rules on an IPO project): no conclusion either way.
            return _Outcome(
                status=item.when_missing,
                body="",
                reason=f"本项目未运行 {', '.join(item.rules)} 规则，无法得出结论",
            )
        lacking = sorted(set(item.rules) & ctx.insufficient_rules)
        if lacking and len(lacking) == len(set(item.rules)):
            return _Outcome(
                status=item.when_missing,
                body="",
                reason=f"{', '.join(lacking)} 数据不足（缺少所需资料或工商数据），无法得出结论，需人工补充",
            )
        body = _not_found_body(item.code, _item_flags(item, ctx.dismissed_flags) or ctx.dismissed_flags)
        if lacking:
            checked = sorted(set(item.rules) - set(lacking))
            body = (
                f"已运行规则 {', '.join(checked)}：{body}。以下规则数据不足、未得出结论：{', '.join(lacking)}"
            )
        return _Outcome(status="generated", body=body, citations=[])

    if facts:
        body, dropped, citations = _narrative(item, (), facts, org_id)
        if not body:
            body = f"已核验并引用 {len(facts)} 条事实，详见正文证据索引。"
        return _Outcome(
            status="generated",
            body=body,
            rows=_table_rows(item, ctx),
            image=_relationship_png(item, facts),
            citations=citations,
            dropped_sentences=dropped,
        )

    return _Outcome(
        status="manual_required",
        body="",
        reason="本项目未取得可用于生成该条目的已校验事实，需人工补充",
    )


def _build_parent_item(item: Any, ctx: BuildContext, outcomes: Mapping[str, _Outcome]) -> _Outcome:
    sub_codes = [f"5-12-14-{index}" for index in range(1, 7)]
    rows: list[dict[str, str]] = []
    any_hit = False
    any_manual = False
    for code in sub_codes:
        outcome = outcomes.get(code)
        confirmed = _flags_for(code, ctx.confirmed_flags)
        if confirmed:
            any_hit = True
            findings = f"命中 {len(confirmed)} 项核查提示"
        elif outcome is not None and outcome.status == "manual_required":
            any_manual = True
            findings = "需人工补充"
        else:
            findings = NOT_FOUND_TEXT
        if confirmed:
            conclusion = "已确认核查提示，详见对应子项"
        elif outcome is not None and outcome.status == "manual_required":
            conclusion = outcome.reason or "需人工补充"
        elif outcome is not None and outcome.body:
            conclusion = outcome.body
        else:
            conclusion = NOT_FOUND_TEXT
        rows.append(
            {
                "subitem": code,
                "method": "规则判定 + 图谱路径",
                "scope": "本项目已校验事实与已确认核查提示",
                "findings": findings,
                "conclusion": conclusion,
            }
        )

    if any_hit:
        body = "本节按六个子项逐项核查，命中情况见下表，复核结论逐项列示。"
    elif any_manual:
        body = "本节按六个子项逐项核查；受限子项已在表中注明需人工补充的数据。"
    else:
        body = f"本节六个子项{NOT_FOUND_TEXT}，复核理由见下表。"
    return _Outcome(status="generated", body=body, rows=rows)


def _item_facts(item: Any, facts: tuple[FactView, ...]) -> tuple[FactView, ...]:
    """Facts cited by an item: its mapping ``facts`` binding, else the SAC catalogue table."""
    kinds = frozenset(getattr(item, "facts", ()) or ()) or FACT_KINDS_BY_CODE.get(item.code)
    if not kinds:
        return ()
    return tuple(fact for fact in facts if fact.kind in kinds)[:MAX_FACTS_PER_ITEM]


#: Rule id prefix -> rule set code (contracts/rulesets/*.yaml).
_RULE_SET_BY_PREFIX: dict[str, str] = {
    "CN": "cn_ipo",
    "PV": "cn_private",
    "HK": "hk_14a",
    "HKC": "hk_cornerstone",
    "KYB": "kyb_ubo",
}


def _rules_ran(item: Any, ctx: BuildContext) -> bool:
    """True when every rule bound to the item belongs to a rule set this project actually ran."""
    sets = {_RULE_SET_BY_PREFIX.get(rule.split("-", 1)[0]) for rule in item.rules}
    return bool(sets) and None not in sets and sets <= set(ctx.rule_set_versions)


def _item_flags(item: Any, flags: tuple[FlagView, ...]) -> tuple[FlagView, ...]:
    """Flags of an item: SAC catalogue references, or the rule ids bound in the mapping."""
    rules = frozenset(getattr(item, "rules", ()) or ())
    return tuple(flag for flag in flags if item.code in flag.sac_refs or flag.rule_id in rules)


def _facts_for(code: str, facts: tuple[FactView, ...]) -> tuple[FactView, ...]:
    kinds = FACT_KINDS_BY_CODE.get(code)
    if not kinds:
        return ()
    return tuple(fact for fact in facts if fact.kind in kinds)[:MAX_FACTS_PER_ITEM]


def _flags_for(code: str, flags: tuple[FlagView, ...]) -> tuple[FlagView, ...]:
    return tuple(flag for flag in flags if code in flag.sac_refs)


def _not_found_body(code: str, dismissed: tuple[FlagView, ...]) -> str:
    reasons = [flag.review_reason for flag in dismissed if code in flag.sac_refs and flag.review_reason]
    note = "；".join(dict.fromkeys(str(reason) for reason in reasons)) or "复核人已确认不存在相关核查提示"
    return f"{NOT_FOUND_TEXT}；复核理由：{note}"


def _flag_summary(flags: tuple[FlagView, ...]) -> str:
    parts = [f"{flag.rule_id}（{flag.severity}）{flag.summary}".strip() for flag in flags]
    return f"已确认核查提示 {len(flags)} 项：" + "；".join(parts)


def _narrative(
    item: Any,
    flags: tuple[FlagView, ...],
    facts: tuple[FactView, ...],
    org_id: uuid.UUID,
) -> tuple[str, int, list[dict[str, Any]]]:
    """Ask the draft model for per-sentence narratives and verify each citation verbatim."""
    if not facts:
        return "", 0, []

    allowed = {str(fact.id): fact for fact in facts}
    flag_payload = [
        {
            "rule_id": flag.rule_id,
            "severity": flag.severity,
            "summary": flag.summary,
            "degraded_level": flag.degraded_level,
        }
        for flag in flags
    ]
    sentences: list[dict[str, Any]] = []
    for start in range(0, len(facts), NARRATIVE_FACTS_PER_CALL):
        batch = facts[start : start + NARRATIVE_FACTS_PER_CALL]
        payload = {
            "item": {"code": item.code, "title": item.title, "source": item.source},
            "confirmed_flags": flag_payload,
            "facts": [
                {
                    "fact_id": str(fact.id),
                    "kind": fact.kind,
                    "quote": fact.quote,
                    "page_start": fact.page_start,
                    "payload": dict(fact.payload),
                }
                for fact in batch
            ],
            "requirements": {
                "rules": [
                    "每一句都必须附带 citations，quote 必须是 facts[].quote 中的逐字片段。",
                    "只能使用 confirmed_flags 与 facts，不得引入其他信息。",
                    "不得判断是否构成关联关系；只陈述已确认事实与复核结论。",
                ]
            },
        }
        result = _draft_completion(
            messages=[
                {"role": "system", "content": _prompt_text()},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            schema=NARRATIVE_SCHEMA,
            source_document_ids=_source_document_ids(batch),
            org_id=org_id,
        )
        sentences.extend(result.get("sentences") or [])
    return _verify_sentences({"sentences": sentences}, allowed)


def _verify_sentences(
    result: Mapping[str, Any],
    allowed: Mapping[str, FactView],
) -> tuple[str, int, list[dict[str, Any]]]:
    kept: list[str] = []
    citations: list[dict[str, Any]] = []
    dropped = 0
    for sentence in result.get("sentences") or []:
        text = str(sentence.get("text") or "").strip()
        if not text:
            continue
        refs = sentence.get("citations") or []
        ok = bool(refs)
        resolved: list[tuple[FactView, str]] = []
        for ref in refs:
            fact = allowed.get(str(ref.get("fact_id", "")))
            quote = str(ref.get("quote", ""))
            if fact is None or not _quote_matches(quote, fact.quote):
                ok = False
                break
            resolved.append((fact, quote))
        if not ok:
            dropped += 1
            continue
        kept.append(text)
        for fact, quote in resolved:
            citations.append(
                {
                    "fact_id": str(fact.id),
                    "document_id": str(fact.document_id),
                    "page_start": fact.page_start,
                    "page_end": fact.page_end,
                    "quote": quote,
                }
            )
    if not kept:
        return "", dropped, []
    # The model already ends each sentence with "。"; join without doubling the separator.
    stripped = [text[:-1] if text.endswith("。") else text for text in kept]
    return "。".join(stripped) + "。", dropped, citations


_QUOTE_TRANSLATION = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
    }
)
_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_quote(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text or "").translate(_QUOTE_TRANSLATION)
    return _WHITESPACE_RE.sub("", folded)


def _quote_matches(quote: str, source: str) -> bool:
    needle = _normalize_quote(quote)
    return bool(needle) and needle in _normalize_quote(source)


def _source_document_ids(facts: tuple[FactView, ...]) -> list[uuid.UUID]:
    """Feed every cited document to ``complete_json`` so it derives public/private itself."""
    return list(dict.fromkeys(fact.document_id for fact in facts))


def _prompt_text() -> str:
    return _PROMPT_PATH.read_text(encoding="utf-8")


def _degraded_level(project: Any, export: Any, ctx: BuildContext) -> int:
    levels = [
        int(getattr(project, "degraded_level", 0) or 0),
        int(getattr(export, "degraded_level", 0) or 0),
        int(ctx.degraded_level or 0),
        *(int(flag.degraded_level or 0) for flag in ctx.confirmed_flags),
        degrade.noted_level(),
    ]
    org_id = getattr(project, "org_id", None)
    try:
        levels.append(degrade.current_level(uuid.UUID(str(org_id)) if org_id else None))
    except Exception:  # pragma: no cover - Redis is best-effort for the level lookup
        logger.warning("export: degrade level lookup failed; using known levels")
    return max(levels)


# --------------------------------------------------------------------------- programmatic tables


def _build_ubo_item(item: Any, ctx: BuildContext) -> _Outcome:
    # Until run-level completeness and evidence are persisted, do not turn an empty
    # projection into a finding that no beneficial owners exist.
    if item.code == "ubo-owners" and ctx.ubo_owners and ctx.ubo_rule_run_id:
        return _Outcome(
            status="generated",
            body=(
                f"以下为规则运行 {ctx.ubo_rule_run_id} 的已保存受益人记录；数据来源、完整性和证件信息须人工核实。"
                + ("存在环形持股，比例为近似值。" if ctx.ubo_cycles_truncated else "")
            ),
            rows=_ubo_rows(ctx.ubo_owners),
        )
    if item.code == "ubo-fallback" and ctx.ubo_rule_run_id:
        fallback = [owner for owner in ctx.ubo_owners if owner.control_type == "senior_management_fallback"]
        if fallback:
            return _Outcome(
                status="generated",
                body="存在高级管理人员兜底记录："
                + "、".join(owner.person_name for owner in fallback)
                + "；证件信息及适用性待人工核实。",
            )
    return _Outcome(
        status="manual_required", body="", reason="受益人计算记录、数据来源或结论完整性需人工核实和补充"
    )


#: Fact payload field -> role of the screened name in the KYC file.
_SCREENING_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("shareholder", "company_name", "发行人"),
    ("officer", "company_name", "发行人"),
    ("shareholder", "holder_name", "股东"),
    ("officer", "person_name", "董监高"),
    ("top_customer", "counterparty_name", "主要客户"),
    ("top_supplier", "counterparty_name", "主要供应商"),
    ("disclosed_related_party", "party_name", "关联方"),
    ("subsidiary", "subsidiary_name", "子公司"),
)


def screening_subjects(facts: tuple[FactView, ...]) -> list[screening.Subject]:
    seen: dict[str, screening.Subject] = {}
    for kind, field_name, role in _SCREENING_FIELDS:
        for fact in facts:
            name = str(dict(fact.payload).get(field_name) or "").strip() if fact.kind == kind else ""
            if name and name not in seen:
                seen[name] = screening.Subject(name=name, role=role)
    return list(seen.values())


def _build_screening_item(item: Any, ctx: BuildContext) -> _Outcome:
    subjects = screening_subjects(ctx.facts)
    if not subjects:
        return _Outcome(
            status="manual_required", body="", reason="本项目没有可筛查的名称（无已校验事实），需人工补充"
        )
    try:
        result = screening.screen(subjects)
    except screening.ScreeningUnavailable as exc:
        return _Outcome(status="manual_required", body="", reason=f"制裁名单暂不可用（{exc}），需人工筛查")
    scope = (
        f"已对 {result.screened} 个名称（发行人、股东、董监高、主要客户与供应商、关联方、子公司）比对 OpenSanctions "
        f"制裁合集（含 OFAC SDN、联合国、欧盟、英国、中国商务部等名单，数据日期 {result.list_date}）。"
        "仅按名称比对，未覆盖 PEP、诉讼与负面新闻，音译差异可能漏检，需人工补充。"
    )
    if not result.matches:
        return _Outcome(status="generated", body=f"{scope}名称比对{NOT_FOUND_TEXT}。")
    rows = [
        {
            "name": match.subject.name,
            "role": match.subject.role,
            "listed_name": match.listed_name,
            "datasets": match.datasets,
            "score": f"{match.score:.0f}",
            "url": match.url,
        }
        for match in result.matches
    ]
    return _Outcome(
        status="generated",
        body=f"{scope}命中 {len(rows)} 项疑似匹配，须人工确认是否为同一主体（核对证件号、出生日期、国籍、地址）。",
        rows=rows,
    )


def _ubo_rows(owners: tuple[UboOwnerView, ...]) -> list[dict[str, str]]:
    rows = []
    for owner in owners:
        path = " → ".join(
            " / ".join(str(step.get(key)) for key in ("rel_type", "edge_key", "ratio") if step.get(key))
            for step in owner.path
        )
        try:
            ratio = f"{Decimal(owner.ratio) * 100:f}%"
        except InvalidOperation:
            ratio = "待核实"
        controls = {
            "equity_25": "持股达到阈值",
            "voting_proxy": "表决权委托",
            "concert_action": "一致行动",
            "agreement_control": "协议控制",
            "senior_management_fallback": "高级管理人员兜底",
        }
        rows.append(
            {
                "name": owner.person_name,
                "ratio": ratio,
                "control_type": controls.get(owner.control_type, owner.control_type),
                "path": path or "待核实",
                "id_number": "待客户提供",
                "completeness": "不完整" if owner.incomplete else "待核实",
            }
        )
    return rows


def _table_rows(item: Any, ctx: BuildContext) -> list[dict[str, str]]:
    if item.table is None:
        return []
    if item.code == "5-12-1-1":
        return _related_party_rows(ctx.facts)
    if getattr(item, "facts", ()):
        return _fact_rows(item, ctx.facts)
    return []


def _fact_rows(item: Any, facts: tuple[FactView, ...]) -> list[dict[str, str]]:
    """Table rows straight from fact payloads: each column key names a payload field."""
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, ...]] = set()
    keys = [column.key for column in item.table.columns]
    for fact in _item_facts(item, facts):
        payload = dict(fact.payload)
        row = {key: _cell(payload.get(key)) for key in keys}
        signature = tuple(row.values())
        if signature not in seen and any(row.values()):
            seen.add(signature)
            rows.append(row)
    return rows


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list | tuple):
        return "、".join(str(entry) for entry in value if entry not in (None, ""))
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _related_party_rows(facts: tuple[FactView, ...]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for fact in facts:
        payload = dict(fact.payload)
        if fact.kind == "disclosed_related_party":
            rows.append(
                {
                    "name": str(payload.get("party_name", "—")),
                    "relation": str(payload.get("relation_text") or payload.get("relation_category") or "—"),
                    "ratio": "—",
                    "evidence": f"事实 {fact.id} 第{fact.page_start}页",
                }
            )
        elif fact.kind == "shareholder":
            rows.append(
                {
                    "name": str(payload.get("holder_name", "—")),
                    "relation": "股东（直接）" if payload.get("is_direct") else "股东（间接）",
                    "ratio": str(payload.get("ratio") or "—"),
                    "evidence": f"事实 {fact.id} 第{fact.page_start}页",
                }
            )
    return rows


def _relationship_png(item: Any, facts: tuple[FactView, ...]) -> bytes | None:
    """Relationship graph for 5-12-1-1: drawn programmatically, never by the LLM."""
    if item.code != "5-12-1-1":
        return None
    try:
        from PIL import Image, ImageDraw
    except ImportError:  # pragma: no cover - Pillow ships with the workspace environment
        logger.warning("export: Pillow is unavailable; relationship graph skipped")
        return None

    names = [
        str(dict(fact.payload).get("party_name") or dict(fact.payload).get("holder_name") or "")
        for fact in facts
    ]
    rows = max(1, len(names))
    width, height = 900, 80 + 60 * rows
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, height // 2 - 22, 240, height // 2 + 22), outline="black", width=2)
    draw.text((60, height // 2 - 6), "Issuer", fill="black")
    for index in range(rows):
        top = 60 + index * 60
        draw.rectangle((620, top, 860, top + 34), outline="black", width=1)
        draw.text((630, top + 10), f"Party {index + 1}", fill="black")
        draw.line((240, height // 2, 620, top + 17), fill="gray", width=1)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


# --------------------------------------------------------------------------- docx / zip


def _file_stem(item: Any) -> str:
    safe = re.sub(r'[\\/:*?"<>|]', "_", item.title).strip() or item.code
    return f"{item.code}_{safe[:80]}"


def _item_file(item: Any, outcome: _Outcome, ctx: BuildContext) -> tuple[bytes, str]:
    """The generated artefact for one item: xlsx for registry data, docx for everything else."""
    if item.code == "5-12-1-2":
        try:
            return _item_xlsx(item, ctx), ".xlsx"
        except ImportError:  # pragma: no cover - openpyxl ships with the workspace environment
            logger.warning("export: openpyxl unavailable; falling back to docx for {}", item.code)
    return _item_docx(item, outcome), ".docx"


def _item_xlsx(item: Any, ctx: BuildContext) -> bytes:
    """Programmatic workbook: one row per disclosed related party (never LLM-generated)."""
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = item.code[:31]
    sheet.append(["关联方名称", "关系类型", "工商来源"])
    for fact in ctx.facts:
        if fact.kind != "disclosed_related_party":
            continue
        payload = dict(fact.payload)
        sheet.append(
            [
                str(payload.get("party_name", "—")),
                str(payload.get("relation_text") or payload.get("relation_category") or "—"),
                "招股书披露（工商登记资料需人工核对）",
            ]
        )
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _item_docx(item: Any, outcome: _Outcome) -> bytes:
    document = Document()
    document.add_heading(f"{item.code} {item.title}", level=1)
    document.add_paragraph(f"状态：{STATUS_LABELS.get(outcome.status, outcome.status)}")
    if outcome.reason:
        document.add_paragraph(f"原因：{outcome.reason}")
    if outcome.body:
        document.add_paragraph(outcome.body)
    if item.table is not None:
        columns = list(item.table.columns)
        table = document.add_table(rows=1, cols=len(columns))
        for index, column in enumerate(columns):
            table.rows[0].cells[index].text = column.label
        for row in outcome.rows:
            cells = table.add_row().cells
            for index, column in enumerate(columns):
                cells[index].text = str(row.get(column.key, column.default or "—"))
    if outcome.image is not None:
        try:
            from docx.shared import Inches

            document.add_picture(BytesIO(outcome.image), width=Inches(6))
        except Exception:  # pragma: no cover - image embedding is best-effort
            logger.warning("export: could not embed relationship graph for {}", item.code)
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _evidence_index(lines: list[str]) -> bytes:
    header = "目录项 | 事实 id | 文档 id | 页码 | 引用原文\n"
    body = "\n".join(lines)
    return (header + body + ("\n" if body else "")).encode("utf-8")


def _zip(files: list[tuple[str, bytes]], manifest: Mapping[str, Any]) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for path, data in files:
            archive.writestr(path, data)
        archive.writestr(manifest_service.MANIFEST_NAME, manifest_service.canonical_manifest_bytes(manifest))
    return buffer.getvalue()


def _count_statuses(items: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"generated": 0, "manual_required": 0, "not_applicable": 0, "failed": 0}
    for item in items:
        status = str(item["status"])
        counts[status] = counts.get(status, 0) + 1
    return counts


# --------------------------------------------------------------------------- SQL repository


class SqlExportRepository:
    """Default persistence adapter (RLS session, soft-deletes the previous item rows)."""

    def load_context(self, org_id: uuid.UUID, project_id: uuid.UUID) -> BuildContext:
        with session_scope(org_id) as session:
            project = session.execute(
                select(Project).where(Project.id == project_id, Project.is_deleted == 0)
            ).scalar_one_or_none()
            if project is None:
                raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")

            flags = list(
                session.execute(
                    select(Flag).where(Flag.project_id == project_id, Flag.is_deleted == 0)
                ).scalars()
            )
            reviews = list(
                session.execute(
                    select(Review)
                    .where(
                        Review.project_id == project_id,
                        Review.target_type == "flag",
                    )
                    .order_by(Review.created_at)
                ).scalars()
            )
            reasons: dict[uuid.UUID, str] = {}
            for review in reviews:
                if review.decision in {"confirm", "dismiss", "acknowledge"}:
                    reasons[review.target_id] = review.reason

            entity_ids = {flag.subject_entity_id for flag in flags} | {
                flag.object_entity_id for flag in flags
            }
            names: dict[uuid.UUID, str] = {}
            if entity_ids:
                names = {
                    row.id: row.name
                    for row in session.execute(
                        select(Entity.id, Entity.name).where(Entity.id.in_(entity_ids))
                    )
                }

            facts = list(
                session.execute(
                    select(Fact)
                    .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
                    .where(
                        ProjectDocument.project_id == project_id,
                        ProjectDocument.is_deleted == 0,
                        Fact.is_deleted == 0,
                        Fact.verify_status.in_(("verified", "verified_fuzzy")),
                    )
                    .order_by(Fact.created_at)
                ).scalars()
            )

            bank_count = int(
                session.execute(
                    select(func.count())
                    .select_from(BankTransaction)
                    .where(
                        BankTransaction.project_id == project_id,
                        BankTransaction.is_deleted == 0,
                    )
                ).scalar_one()
            )

            versions: dict[str, str] = {}
            latest_run: dict[str, uuid.UUID] = {}
            for code, version, run_id in session.execute(
                select(RuleSet.code, RuleSet.version, RuleRun.id)
                .join(RuleRun, RuleRun.rule_set_id == RuleSet.id)
                .where(
                    RuleRun.project_id == project_id,
                    RuleRun.status == "succeeded",
                    RuleRun.is_deleted == 0,
                )
                .order_by(RuleRun.started_at)
            ):
                versions[str(code)] = str(version)
                latest_run[str(code)] = run_id
            insufficient = frozenset(
                str(flag.rule_id)
                for flag in flags
                if flag.outcome == "data_insufficient" and flag.rule_run_id in set(latest_run.values())
            )

            available = set()
            if bank_count:
                available.add(BANK)
            kinds = {fact.kind for fact in facts}
            if "contract_term" in kinds:
                available.add(CONTRACTS)
            if "visit_record" in kinds:
                available.add(VISITS)
            if "confirmation" in kinds:
                available.add(CONFIRMATIONS)

            ubo_run = session.execute(
                select(RuleRun)
                .join(RuleSet, RuleRun.rule_set_id == RuleSet.id)
                .where(
                    RuleRun.project_id == project_id,
                    RuleRun.is_deleted == 0,
                    RuleSet.code == "kyb_ubo",
                    RuleRun.ubo_entity_id == project.issuer_entity_id,
                    RuleRun.ubo_revision.is_not(None),
                )
                .order_by(RuleRun.ubo_revision.desc())
                .limit(1)
            ).scalar_one_or_none()
            ubo_rows: list[UboResult] = []
            if (
                project.scenario == "kyb"
                and project.issuer_entity_id
                and PENDING_PRIVATE_REVIEW not in (project.status_reason or "")
                and ubo_run
                and ubo_result_is_current(latest_project_run(session, project_id), ubo_run)
                and private_documents_ready(session, project_id)
                and not private_evidence_newer(session, project_id, ubo_run.created_at)
            ):
                ubo_rows = list(
                    session.scalars(
                        select(UboResult)
                        .where(
                            UboResult.org_id == org_id,
                            UboResult.project_id == project_id,
                            UboResult.entity_id == project.issuer_entity_id,
                            UboResult.rule_run_id == ubo_run.id,
                            UboResult.is_deleted == 0,
                        )
                        .order_by(UboResult.ratio.desc(), UboResult.person_name, UboResult.id)
                    ).all()
                )
            return BuildContext(
                ubo_rule_run_id=ubo_run.id if ubo_rows and ubo_run else None,
                ubo_cycles_truncated=bool(ubo_rows and ubo_run and ubo_run.ubo_cycles_truncated),
                ubo_owners=tuple(
                    UboOwnerView(
                        person_name=row.person_name,
                        ratio=str(row.ratio),
                        control_type=row.control_type,
                        path=tuple(step for step in (row.path or []) if isinstance(step, dict)),
                        incomplete=row.incomplete,
                        missing_note=row.missing_note,
                    )
                    for row in ubo_rows
                ),
                confirmed_flags=tuple(
                    _flag_view(flag, reasons, names) for flag in flags if flag.review_status == "confirmed"
                ),
                dismissed_flags=tuple(
                    _flag_view(flag, reasons, names) for flag in flags if flag.review_status == "dismissed"
                ),
                facts=tuple(_fact_view(fact) for fact in facts),
                available=frozenset(available),
                insufficient_rules=insufficient,
                rule_set_versions=versions,
                degraded_level=int(project.degraded_level or 0),
            )

    def save_items(
        self,
        *,
        org_id: uuid.UUID,
        export_id: uuid.UUID,
        project_id: uuid.UUID,
        actor: str,
        items: list[dict[str, Any]],
    ) -> None:
        del project_id  # export_id already scopes the rows
        with session_scope(org_id) as session:
            session.execute(
                update(ExportItem)
                .where(ExportItem.export_id == export_id, ExportItem.is_deleted == 0)
                .values(is_deleted=1, updated_by=actor)
            )
            for item in items:
                session.add(
                    ExportItem(
                        org_id=org_id,
                        export_id=export_id,
                        code=str(item["code"]),
                        title=str(item["title"]),
                        status=str(item["status"]),
                        reason=item.get("reason"),
                        object_key=item.get("object_key"),
                        sha256=item.get("sha256"),
                        sort_order=int(item["sort_order"]),
                        created_by=actor,
                        updated_by=actor,
                    )
                )

    def finish(
        self,
        *,
        org_id: uuid.UUID,
        export_id: uuid.UUID,
        actor: str,
        object_key: str,
        manifest: dict[str, Any],
        manifest_sha256: str,
        item_counts: dict[str, int],
        degraded_level: int,
        template_version: int,
    ) -> None:
        with session_scope(org_id) as session:
            result = session.execute(
                update(Export)
                .where(Export.id == export_id)
                .values(
                    status="awaiting_approval",
                    object_key=object_key,
                    manifest=manifest,
                    manifest_sha256=manifest_sha256,
                    item_counts=item_counts,
                    degraded_level=int(degraded_level),
                    template_version=int(template_version),
                    error=None,
                    updated_by=actor,
                )
            )
            if getattr(result, "rowcount", 0) == 0:  # pragma: no cover - row locked by the request layer
                raise NexusError("EXPORT_NOT_FOUND", f"export {export_id} not found")

    def fail(self, *, org_id: uuid.UUID, export_id: uuid.UUID, actor: str, error: str) -> None:
        with session_scope(org_id) as session:
            session.execute(
                update(Export)
                .where(Export.id == export_id)
                .values(status="failed", error=error, updated_by=actor)
            )


def _flag_view(flag: Flag, reasons: Mapping[uuid.UUID, str], names: Mapping[uuid.UUID, str]) -> FlagView:
    subject = names.get(flag.subject_entity_id) if flag.subject_entity_id else None
    obj = names.get(flag.object_entity_id) if flag.object_entity_id else None
    summary = " → ".join(str(part) for part in (subject, obj) if part)
    return FlagView(
        id=flag.id,
        rule_id=flag.rule_id,
        rule_version=flag.rule_version,
        severity=flag.severity,
        outcome=flag.outcome,
        sac_refs=tuple(flag.sac_refs or ()),
        review_status=flag.review_status,
        review_reason=reasons.get(flag.id),
        degraded_level=int(flag.degraded_level or 0),
        summary=summary,
    )


def _fact_view(fact: Fact) -> FactView:
    return FactView(
        id=fact.id,
        kind=fact.kind,
        quote=fact.quote,
        document_id=fact.document_id,
        page_start=fact.page_start,
        page_end=fact.page_end,
        payload=dict(fact.payload or {}),
    )


# --------------------------------------------------------------------------- request orchestration


@dataclass(frozen=True)
class _LoadedRequest:
    project: Any
    export: Any
    asset: TemplateAsset
    template_version: int
    cleanup: Callable[[], None] | None = None


def _load_request(
    principal: Principal, project_id: uuid.UUID, req: Any, *, claim: bool = True
) -> _LoadedRequest:
    """Load project/export/template; ``claim`` marks the export ``building`` under a row lock."""
    with session_scope(principal.org_id) as session:
        project = session.execute(
            select(Project).where(Project.id == project_id, Project.is_deleted == 0).with_for_update()
        ).scalar_one_or_none()
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")

        export = session.execute(
            select(Export)
            .where(
                Export.id == req.export_id,
                Export.project_id == project_id,
                Export.is_deleted == 0,
            )
            .with_for_update()
        ).scalar_one_or_none()
        if export is None:
            raise NexusError("EXPORT_NOT_FOUND", f"export {req.export_id} not found")
        if export.status == "building":
            raise NexusError("PIPELINE_RUNNING", "the export is already being built")
        if export.status not in {"pending", "failed"}:
            raise NexusError("EXPORT_NOT_READY", f"export status is {export.status}")

        template = session.execute(
            select(DdTemplate).where(
                DdTemplate.id == req.template_id,
                DdTemplate.is_deleted == 0,
            )
        ).scalar_one_or_none()
        if template is None or template.org_id not in {None, principal.org_id}:
            raise NexusError("TEMPLATE_NOT_FOUND", f"template {req.template_id} not found")

        asset, cleanup = _resolve_asset(principal.org_id, template)
        if claim:
            export.status = "building"
            export.updated_by = principal.actor
        export.template_id = template.id
        version = int(template.version)
    return _LoadedRequest(
        project=project,
        export=export,
        asset=asset,
        template_version=version,
        cleanup=cleanup,
    )


def _resolve_asset(
    org_id: uuid.UUID,
    template: DdTemplate,
) -> tuple[TemplateAsset, Callable[[], None] | None]:
    builtin = get_templates()
    if template.code in builtin and template.org_id is None:
        return builtin[template.code], None

    directory = tempfile.TemporaryDirectory(prefix="nexus-template-")
    root = Path(directory.name)
    docx_path = root / "template.docx"
    mapping_path = root / "mapping.yaml"
    docx_path.write_bytes(storage.get_object(storage.exports_bucket(org_id), template.docx_object_key))
    mapping_path.write_text(template.mapping_yaml, encoding="utf-8")
    mapping = load_mapping(mapping_path)
    asset = TemplateAsset(
        code=mapping.code,
        kind=mapping.kind,
        docx_path=docx_path,
        mapping_path=mapping_path,
        placeholders=extract_placeholders(docx_path),
        items=list(mapping.items),
    )
    return asset, directory.cleanup


def dispatch_export_request(
    principal: Principal,
    project_id: uuid.UUID,
    req: Any,
) -> Any:
    """HTTP entry point: validate, enqueue ``agent.draft_export`` and return immediately.

    The build itself takes many minutes (one DeepSeek call per 20 facts), so it must not run inside
    the gateway request. The task owns the export lock, writes the final status and its own
    ``pipeline_tasks`` row; the caller polls ``GET /projects/{id}/exports/{export_id}``.
    """
    from nexus_agent.tasks import draft_export
    from nexus_common.context import trace_id_var
    from nexus_contracts.generated.internal import ExportBuildResult

    loaded = _load_request(principal, project_id, req, claim=False)
    run_no = int(getattr(loaded.project, "current_run_no", 0) or 0)
    draft_export.delay(
        org_id=str(principal.org_id),
        actor=principal.actor,
        project_id=str(loaded.project.id),
        export_id=str(req.export_id),
        run_no=run_no,
        trace_id=trace_id_var.get() or "",
    )
    return ExportBuildResult(
        export_id=req.export_id,
        status="building",
        item_counts={},
        manifest_sha256=None,
    )


def build_export_request(
    principal: Principal,
    project_id: uuid.UUID,
    req: Any,
    *,
    repository: ExportRepository | None = None,
) -> Any:
    """HTTP entry point: lock, claim, build; failures leave the export ``failed`` (async contract)."""
    from nexus_contracts.generated.internal import ExportBuildResult

    repo = repository or SqlExportRepository()
    with _export_lock(project_id) as acquired:
        if not acquired:
            # A crashed build leaves the row in ``building``; the retry must make the failure visible
            # instead of leaving the caller polling forever.
            repo.fail(
                org_id=principal.org_id,
                export_id=uuid.UUID(str(req.export_id)),
                actor=principal.actor,
                error="PIPELINE_RUNNING",
            )
            raise NexusError("PIPELINE_RUNNING", "an export build is already running for this project")

        loaded = _load_request(principal, project_id, req)
        try:
            result = build_export(
                loaded.project,
                loaded.export,
                loaded.asset,
                repository=repo,
                org_id=principal.org_id,
                actor=principal.actor,
                template_version=loaded.template_version,
            )
        except NexusError as exc:
            repo.fail(
                org_id=principal.org_id,
                export_id=uuid.UUID(str(loaded.export.id)),
                actor=principal.actor,
                error=exc.code,
            )
            return ExportBuildResult(
                export_id=req.export_id,
                status="failed",
                item_counts={},
                manifest_sha256=None,
                error=exc.code,
            )
        finally:
            if loaded.cleanup is not None:
                loaded.cleanup()

        return ExportBuildResult(
            export_id=req.export_id,
            status="awaiting_approval",
            item_counts=result.item_counts,
            manifest_sha256=result.manifest_sha256,
            error=None,
        )


__all__ = [
    "BANK",
    "CONFIRMATIONS",
    "CONTRACTS",
    "NOT_FOUND_TEXT",
    "REQUIRED_DATA",
    "VISITS",
    "BuildContext",
    "BuildResult",
    "FactView",
    "FlagView",
    "SqlExportRepository",
    "build_export",
    "build_export_request",
]
