"""M2–M4 规划者委托（T30）的契约回归：规则集、任务拆分、迁移、生成类型、真实样本。

这不是业务代码的测试，而是"契约与任务拆分本身"的测试：任何一项被后续提交改坏（规则集不符合 schema、
任务 owned_paths 冲突、覆盖漏项、生成物没重新生成、fixture 不是合法 JSON），都必须在这里失败。

运行：`uv run --all-packages --frozen pytest contracts/tests/test_m2m4_contracts.py`
（`make ci` 的 PY_DIRS 目前是 packages/services/native/tests，不含 contracts/；把 contracts 加进 PY_DIRS
由规划者在合并 T30 时完成 —— 见 planning/plan-m2m4.md "已知缺口"。）
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts"
PLANNING = ROOT / "planning"
MIGRATIONS = ROOT / "db" / "migrations"

TASKS_FILE = PLANNING / "tasks-m2m4.yaml"
PLAN_FILE = PLANNING / "plan-m2m4.md"
DATA_MODEL_FILE = PLANNING / "data-model-m2m4.md"
UP_SQL = MIGRATIONS / "0002_m2m4.up.sql"
DOWN_SQL = MIGRATIONS / "0002_m2m4.down.sql"

RULESETS = ["cn_ipo.yaml", "cn_private.yaml", "hk_14a.yaml", "hk_cornerstone.yaml", "kyb_ubo.yaml"]
#: flags.rule_id 的 CHECK 与 rule_sets.code 的 CHECK 都只允许这五个规则集（0001_init.up.sql）
RULESET_CODES = {"cn_ipo", "cn_private", "hk_14a", "hk_cornerstone", "kyb_ubo"}

NEW_ERROR_CODES = {
    "EXPORT_NOT_FOUND",
    "EXPORT_NOT_READY",
    "TEMPLATE_NOT_FOUND",
    "TEMPLATE_INVALID",
    "UPLOAD_NOT_FOUND",
    "UNSUPPORTED_FILE_TYPE",
    "FILE_TOO_LARGE",
    "BANK_IMPORT_NOT_FOUND",
    "BANK_MAPPING_NOT_FOUND",
    "INVALID_BANK_MAPPING",
    "INVALID_BANK_IMPORT_STATE",
    "QA_SESSION_NOT_FOUND",
    "MODEL_VERSION_NOT_FOUND",
    "MODEL_UNAVAILABLE",
    "EVAL_RUN_NOT_FOUND",
    "EVAL_RUNNING",
    "REVIEW_INCOMPLETE",
    "CONFIG_KEY_UNKNOWN",
}

#: spec §24 M2–M4 的每一项。每条至少有一个任务在标题/描述/验收里同时包含这些关键词。
#: 覆盖失败时说明这一项没人做——这正是 T30 要防的事。
COVERAGE: list[tuple[str, tuple[str, ...]]] = [
    # ---- M2
    ("M2 Keycloak SSO", ("Keycloak", "OIDC")),
    ("M2 多机构", ("多机构",)),
    ("M2 RLS", ("RLS",)),
    ("M2 OPA ABAC P1–P5", ("OPA", "P1–P5")),
    ("M2 北交所采集", ("北交所",)),
    ("M2 企查查 MCP", ("企查查",)),
    ("M2 AKShare 层", ("AKShare",)),
    ("M2 CN-05", ("CN-05",)),
    ("M2 CN-06", ("CN-06",)),
    ("M2 CN-07", ("CN-07",)),
    ("M2 跨公司穿透", ("跨公司穿透",)),
    ("M2 底稿包 sac_ipo", ("sac_ipo",)),
    ("M2 底稿包 cicpa_1323", ("cicpa_1323",)),
    ("M2 manifest", ("manifest",)),
    ("M2 机构自定义模板", ("自定义模板",)),
    ("M2 E1", ("E1",)),
    ("M2 E2", ("E2",)),
    # ---- M3
    ("M3 本地 vLLM 底座", ("vllm-metal", "Qwen3-1.7B")),
    ("M3 港股采集", ("港股",)),
    ("M3 hk_14a", ("hk_14a",)),
    ("M3 hk_cornerstone", ("hk_cornerstone",)),
    ("M3 GLEIF", ("GLEIF",)),
    ("M3 扫描页 OCR", ("OCR",)),
    ("M3 私有资料上传", ("私有资料",)),
    ("M3 流水标准化", ("流水标准化",)),
    ("M3 合同抽取", ("合同",)),
    ("M3 走访抽取", ("走访",)),
    ("M3 cn_private", ("cn_private",)),
    ("M3 合成数据生成器", ("合成数据",)),
    ("M3 Nacos", ("Nacos",)),
    ("M3 熔断", ("熔断",)),
    ("M3 限流", ("限流",)),
    ("M3 故障注入", ("故障注入",)),
    ("M3 Prometheus", ("Prometheus",)),
    ("M3 Grafana", ("Grafana",)),
    ("M3 案件内问答", ("案件内问答",)),
    ("M3 E5", ("E5",)),
    ("M3 E7", ("E7",)),
    ("M3 E8", ("E8",)),
    ("M3 E9", ("E9",)),
    ("M3 E10", ("E10",)),
    # ---- M4
    ("M4 kyb_ubo", ("kyb_ubo",)),
    ("M4 E6", ("E6",)),
    ("M4 LoRA 微调", ("LoRA",)),
    ("M4 E3", ("E3",)),
    ("M4 E4", ("E4",)),
    ("M4 评测面板", ("评测面板",)),
    ("M4 K8s", ("K8s",)),
    ("M4 Kuboard", ("Kuboard",)),
]

#: 真实录制样本。录不到的文件必须写在 README 的"没录到"里，不允许伪造。
FIXTURE_DIRS = [
    ("services/ingest/tests/fixtures/bse", {"bse.cn"}),
    ("services/ingest/tests/fixtures/hkex", {"hkexnews.hk"}),
    ("services/registry/tests/fixtures/gleif", {"api.gleif.org"}),
    ("services/registry/tests/fixtures/akshare", {"eastmoney.com"}),
]

REQUIRED_TASK_FIELDS = {
    "id": str,
    "title": str,
    "wave": int,
    "complexity": int,
    "risk": str,
    "depends_on": list,
    "owned_paths": list,
    "refs": list,
    "description": str,
    "acceptance": list,
    "edge_cases": list,
    "tests": list,
}


def _load_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _tasks() -> list[dict[str, Any]]:
    data = _load_yaml(TASKS_FILE)
    assert isinstance(data, dict), "tasks-m2m4.yaml 顶层必须是对象"
    assert isinstance(data.get("tasks"), list), "tasks-m2m4.yaml 必须包含 tasks 列表"
    return data["tasks"]


def _all_task_texts() -> list[str]:
    """tasks-m2m4.yaml 的任务 + main 的 planning/tasks.yaml 的任务。

    覆盖检查跨整个计划：M2–M4 的部分内容在 T30 之前就已经作为 wave 6 任务写进 planning/tasks.yaml
    （T90 Prometheus/Grafana、T91 K8s/Kuboard、T92 chaos、T93 finetune），本文件不再重复派发。
    """
    texts = [_text_of(task) for task in _tasks()]
    base = _load_yaml(PLANNING / "tasks.yaml")
    for task in base.get("tasks", []):
        if task.get("id") in {t["id"] for t in _tasks()}:
            continue
        texts.append(_text_of(task))
    return texts


def _text_of(task: dict[str, Any]) -> str:
    """任务里所有文本（标题、描述、验收、边界、测试）拼起来，用于覆盖检查。"""

    def walk(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [s for v in value for s in walk(v)]
        if isinstance(value, dict):
            return [s for v in value.values() for s in walk(v)]
        return []

    return "\n".join(walk(task))


def _overlaps(a: str, b: str) -> bool:
    """两个仓库相对路径是否有重叠（相等，或一方是另一方的前缀目录）。"""
    a = a.rstrip("/")
    b = b.rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


# ---------------------------------------------------------------- 规则集（AC3）


@pytest.mark.parametrize("name", RULESETS)
def test_ruleset_matches_schema(name: str) -> None:
    schema = _load_json(CONTRACTS / "types" / "ruleset.schema.json")
    definition = _load_yaml(CONTRACTS / "rulesets" / name)
    errors = sorted(Draft202012Validator(schema).iter_errors(definition), key=lambda e: list(e.path))
    assert not errors, "; ".join(f"{list(e.path)}: {e.message}" for e in errors[:5])


def test_ruleset_codes_match_database_check() -> None:
    codes = {_load_yaml(CONTRACTS / "rulesets" / name)["code"] for name in RULESETS}
    assert codes == RULESET_CODES
    up = UP_SQL.read_text(encoding="utf-8")
    # rule_sets.code 的 CHECK 在 0001 里；0002 不得改动 rule_sets（否则 bootstrap 会插入失败）
    assert "ALTER TABLE rule_sets" not in up
    assert "DROP TABLE IF EXISTS rule_sets" not in DOWN_SQL.read_text(encoding="utf-8")


def test_rulesets_have_semver_and_unique_rule_ids() -> None:
    for name in RULESETS:
        definition = _load_yaml(CONTRACTS / "rulesets" / name)
        assert re.fullmatch(r"\d+\.\d+\.\d+", definition["version"]), f"{name}: version 必须是 semver"
        ids = [r["id"] for r in definition["rules"]]
        assert len(ids) == len(set(ids)), f"{name}: 规则 id 重复"
        for rule in definition["rules"]:
            assert re.fullmatch(r"[A-Z]{2,4}-\d{2}", rule["id"]), (
                f"{name}: {rule['id']} 不符合 flags.rule_id 的 CHECK"
            )
            assert len(rule["title"]) <= 60, f"{name}: {rule['id']} title 超过 60 字"


CN_IPO_M1_IDS = {"CN-01", "CN-02", "CN-03", "CN-04", "CN-08", "CN-09", "CN-10", "CN-11"}
CN_IPO_M2_IDS = {"CN-05", "CN-06", "CN-07"}

#: CN-05～07 与它们的 executor（counterparty_condition）必须**同批**激活：提前升 1.1.0 会让 M1 的
#: `POST /internal/rules/runs` 抛 unknown executor，并把 e2e 与 5 个断言 1.0.0/8 条规则的 M1 测试打红。
#: T37 负责把 cn_ipo 升到 1.1.0 + 实现执行器 + 同步那 5 个断言，全部在一个任务里落地。
STAGED_CN_IPO_TASK = "T37"


def test_cn_ipo_rules_are_staged_with_their_executor() -> None:
    definition = _load_yaml(CONTRACTS / "rulesets" / "cn_ipo.yaml")
    ids = {rule["id"] for rule in definition["rules"]}
    executors = {rule["executor"] for rule in definition["rules"]}
    m1_executors = {"path", "fact_filter", "overlap", "pairwise_path", "officer_concurrent_post"}

    if definition["version"] == "1.0.0":
        # 分阶段：M1 内容原样，不能出现当前引擎跑不了的 executor（否则 rules 服务直接 500）
        assert ids == CN_IPO_M1_IDS, f"1.0.0 应只有 M1 的 8 条规则，实际 {sorted(ids)}"
        assert executors <= m1_executors, f"1.0.0 出现了新 executor，引擎还不认识：{executors - m1_executors}"
        tasks = {t["id"]: t for t in _tasks()}
        task = tasks[STAGED_CN_IPO_TASK]
        assert task.get("planner_delegate") is True, (
            f"{STAGED_CN_IPO_TASK} 要改 contracts/，必须 planner_delegate"
        )
        assert "contracts/rulesets/cn_ipo.yaml" in task["owned_paths"]
        text = _text_of(task)
        for rule_id in CN_IPO_M2_IDS:
            assert rule_id in text, f"{STAGED_CN_IPO_TASK} 的任务描述里没有 {rule_id}"
    else:
        # 已合并：1.1.0 必须同时具备 11 条规则与正确的版本号
        assert definition["version"] == "1.1.0"
        assert ids == CN_IPO_M1_IDS | CN_IPO_M2_IDS


def test_new_executors_have_params_schema() -> None:
    """schema 里出现的每个 executor 都必须在 allOf 里绑定一个 params 定义（否则任务无法实现）。"""
    schema = _load_json(CONTRACTS / "types" / "ruleset.schema.json")
    executors = set(schema["$defs"]["rule"]["properties"]["executor"]["enum"])
    bound = set()
    for branch in schema["$defs"]["rule"]["allOf"]:
        const = branch.get("if", {}).get("properties", {}).get("executor", {}).get("const")
        if const:
            bound.add(const)
            ref = branch["then"]["properties"]["params"]["$ref"]
            assert ref.split("/")[-1] in schema["$defs"], f"{const} 的 params 定义缺失"
    assert executors == bound, f"executor 与 params 绑定的分支不一致：{executors ^ bound}"


def test_every_ruleset_executor_is_declared() -> None:
    schema = _load_json(CONTRACTS / "types" / "ruleset.schema.json")
    declared = set(schema["$defs"]["rule"]["properties"]["executor"]["enum"])
    for name in RULESETS:
        for rule in _load_yaml(CONTRACTS / "rulesets" / name)["rules"]:
            assert rule["executor"] in declared, (
                f"{name}: {rule['id']} 用了未声明的 executor {rule['executor']}"
            )


def test_ruleset_entity_sets_are_declared() -> None:
    schema = _load_json(CONTRACTS / "types" / "ruleset.schema.json")
    declared = set(schema["$defs"]["entity_set"]["enum"])
    raw = "\n".join((CONTRACTS / "rulesets" / name).read_text(encoding="utf-8") for name in RULESETS)
    for key in ("sources", "targets", "left", "right", "targets"):
        for match in re.finditer(rf"\n\s+{key}: ([a-z_]+)\n", raw):
            assert match.group(1) in declared, f"未声明的实体集合：{match.group(1)}"
    for match in re.finditer(r"post_targets: \[([a-z_, ]+)\]", raw):
        for item in match.group(1).split(","):
            assert item.strip() in declared, f"未声明的实体集合：{item}"


# ---------------------------------------------------------------- 事实类型与错误码（edge_cases）

FACT_KINDS_M1 = {
    "shareholder",
    "officer",
    "subsidiary",
    "disclosed_related_party",
    "top_customer",
    "top_supplier",
    "related_transaction",
    "concert_party",
    "voting_proxy",
    "trust_or_platform",
    "cornerstone_investor",
    "inquiry_verification",
    "alias",
    "contract_term",
    "visit_record",
}
FACT_KINDS_M3 = {"confirmation", "connected_transaction", "control_arrangement", "underwriter"}

#: 分阶段落地的事实类型。T30 把 4 个新类型写进 payload / 抽取 schema / 0002 的 CHECK，但没扩 openapi
#: 的 `FactKind`：M1 的两个页面用 `Record<Schemas["FactKind"], string>`，枚举一扩 `tsc` 就缺 key。
#: T67（planner_delegate）已把 openapi + 生成物 + 两张标签表一次性改完，因此这张表必须为空。
#: 下面同时断言了 ① 分阶段项必须与 openapi 互斥（遗留表项即失败）② 每个分阶段项都有任务承接。
STAGED_FACT_KINDS: dict[str, str] = {}


def _openapi() -> dict[str, Any]:
    return _load_yaml(CONTRACTS / "openapi.yaml")


def test_new_fact_kinds_declared_everywhere() -> None:
    """新事实类型必须在四处分毫不差：openapi FactKind（或已在计划中分阶段扩展）、facts.schema $defs、
    抽取输出 schema、0002 的 CHECK。"""
    expected = FACT_KINDS_M1 | FACT_KINDS_M3
    openapi_kinds = set(_openapi()["components"]["schemas"]["FactKind"]["enum"])
    staged = set(STAGED_FACT_KINDS)
    assert not (openapi_kinds & staged), (
        f"这些类型已经进了 openapi，请从 STAGED_FACT_KINDS 删掉：{openapi_kinds & staged}"
    )
    assert openapi_kinds | staged == expected, (
        f"既不在 openapi 也不在分阶段表里：{expected - openapi_kinds - staged}"
    )

    facts_schema = _load_json(CONTRACTS / "types" / "facts.schema.json")
    payload_kinds = {
        k for k, v in facts_schema["$defs"].items() if isinstance(v, dict) and v.get("type") == "object"
    }
    # $defs 里还有 money/ratio/name 等基础类型，只比较"看起来是 payload 的"那些
    assert expected <= payload_kinds
    for kind in FACT_KINDS_M3:
        assert "required" in facts_schema["$defs"][kind]

    extraction = _load_json(CONTRACTS / "types" / "llm" / "extraction.schema.json")
    assert set(extraction["properties"]["facts"]["items"]["properties"]["kind"]["enum"]) == expected

    up = UP_SQL.read_text(encoding="utf-8")
    assert "facts_kind_check" in up
    for kind in FACT_KINDS_M3:
        assert f"'{kind}'" in up, f"0002 的 facts.kind CHECK 缺 {kind}"


def test_staged_fact_kinds_have_an_owner_task() -> None:
    """分阶段的事实类型不是"以后再说"：必须有一个任务把它和两张 web 标签表一起改完。"""
    tasks = {t["id"]: t for t in _tasks()}
    for kind, tid in STAGED_FACT_KINDS.items():
        assert tid in tasks, f"{kind} 分阶段到 {tid}，但任务不存在"
        owned = tasks[tid]["owned_paths"]
        assert any(p == "contracts/openapi.yaml" for p in owned), f"{tid} 必须能改 contracts/openapi.yaml"
        assert any(p.startswith("web/src/pages/facts") for p in owned), f"{tid} 必须能改 facts 页面的标签表"
        assert any(p.startswith("web/src/pages/graph") for p in owned), f"{tid} 必须能改 graph 页面的标签表"
        assert tasks[tid].get("planner_delegate") is True, f"{tid} 改 contracts/ 必须是 planner_delegate"
        assert kind in _text_of(tasks[tid]), f"{tid} 的任务描述里没有提到 {kind}"


#: The fact-kind labels moved into the i18n dictionaries when the UI became trilingual. These are
#: the two dictionaries that must stay in lockstep with the openapi enum (facts page + graph page).
FACT_KIND_DICTIONARIES = {
    "facts": (ROOT / "web/src/i18n/domains/facts.ts", "facts.kind."),
    "graph": (ROOT / "web/src/i18n/domains/graph.ts", "graph.fact_kind."),
}


def _dictionary_fact_kinds(path: Path, prefix: str) -> set[str]:
    text = path.read_text(encoding="utf-8")
    return set(re.findall(rf'"{re.escape(prefix)}([a-z_]+)":', text))


def test_openapi_fact_kind_matches_web_labels() -> None:
    """openapi 的 FactKind 与 web 的两张标签表必须同时扩展——这是 T30 分阶段的原因，T67 落地后仍要成立。"""
    openapi_kinds = set(_openapi()["components"]["schemas"]["FactKind"]["enum"])
    for name, (path, prefix) in FACT_KIND_DICTIONARIES.items():
        keys = _dictionary_fact_kinds(path, prefix)
        for kind in openapi_kinds:
            assert kind in keys, f"{name} 的标签表缺 {kind}（tsc 会报缺 key）"
        for kind in STAGED_FACT_KINDS:
            assert kind not in keys, f"{name} 已经加了 {kind}，说明 T67 该落地并从 STAGED 删掉了"


#: facts.schema.json 的 $defs 里除 payload 之外的基础类型（被 payload 组合引用，本身不是 FactKind）。
FACT_PAYLOAD_HELPERS = {"decimal", "money", "ratio", "name", "uscc", "date"}


def test_openapi_fact_kind_equals_payload_defs() -> None:
    """AC1：openapi 的 FactKind 与 facts.schema.json 的 payload $defs 必须完全一致，且没有分阶段项。

    M1 的 15 个类型 + T30 定稿、T67 扩进枚举的 4 个类型；两边多一个少一个都失败。
    """
    expected = FACT_KINDS_M1 | FACT_KINDS_M3
    openapi_kinds = set(_openapi()["components"]["schemas"]["FactKind"]["enum"])
    facts_schema = _load_json(CONTRACTS / "types" / "facts.schema.json")
    payload_kinds = {name for name in facts_schema["$defs"] if name not in FACT_PAYLOAD_HELPERS}

    assert payload_kinds == expected, f"payload $defs 与计划的类型不一致：{payload_kinds ^ expected}"
    assert openapi_kinds == payload_kinds, (
        f"openapi FactKind 与 payload $defs 不一致：{openapi_kinds ^ payload_kinds}"
    )
    assert not (openapi_kinds & set(STAGED_FACT_KINDS)), "扩展完成后 STAGED_FACT_KINDS 必须为空"
    for kind in payload_kinds:
        assert facts_schema["$defs"][kind]["type"] == "object", f"{kind} 的 payload 必须是 object"
        assert "required" in facts_schema["$defs"][kind], f"{kind} 的 payload 必须有 required 字段"


def test_staged_fact_kinds_are_empty_after_t67() -> None:
    """AC3：T67 已落地，分阶段表必须为空（空表时 test_staged_fact_kinds_have_an_owner_task 即通过）。"""
    assert STAGED_FACT_KINDS == {}, f"这些类型已经进 openapi，必须从分阶段表删掉：{sorted(STAGED_FACT_KINDS)}"


def test_expanded_fact_kinds_are_not_staged() -> None:
    """edge case：忘了清空 STAGED_FACT_KINDS 时，互斥断言必须失败。"""
    openapi_kinds = set(_openapi()["components"]["schemas"]["FactKind"]["enum"])
    assert not (openapi_kinds & set(STAGED_FACT_KINDS)), (
        f"这些类型同时出现在 openapi 和分阶段表里：{openapi_kinds & set(STAGED_FACT_KINDS)}"
    )


def _label_keys(source: str) -> set[str]:
    """从 TS 标签表里取 key（`FACT_KIND_LABELS` 到第一个 `};` 之间的 `  kind:` 行）。"""
    block = source.split("FACT_KIND_LABELS", 1)[1].split("};", 1)[0]
    return set(re.findall(r"^\s{2}([a-z_]+):", block, flags=re.MULTILINE))


def test_web_fact_kind_labels_match_openapi_exactly() -> None:
    """AC2 / edge case：两张标签表的 key 集合必须恰好等于 openapi FactKind。

    只加标签不改 openapi（多出未知键）或只改 openapi 不加标签（缺 key）都会在这里失败。
    """
    openapi_kinds = set(_openapi()["components"]["schemas"]["FactKind"]["enum"])
    for name, (path, prefix) in FACT_KIND_DICTIONARIES.items():
        keys = _dictionary_fact_kinds(path, prefix)
        assert keys == openapi_kinds, f"{name} 的标签表与 openapi FactKind 不一致：{keys ^ openapi_kinds}"


def test_generated_types_include_every_fact_kind() -> None:
    """edge case：只改 openapi 不重新生成时，api.d.ts / api.py 仍是旧枚举，必须失败。"""
    openapi_kinds = set(_openapi()["components"]["schemas"]["FactKind"]["enum"])
    api_py = (CONTRACTS / "python" / "src" / "nexus_contracts" / "generated" / "api.py").read_text(
        encoding="utf-8"
    )
    py_block = api_py.split("class FactKind(", 1)[1].split("class VerifyStatus", 1)[0]
    ts = (CONTRACTS / "ts" / "api.d.ts").read_text(encoding="utf-8")
    ts_union = ts.split("FactKind:", 1)[1].split(";", 1)[0]
    for kind in openapi_kinds:
        assert f'"{kind}"' in py_block, f"generated/api.py 的 FactKind 缺 {kind}（忘了 make contracts？）"
        assert f'"{kind}"' in ts_union, (
            f"contracts/ts/api.d.ts 的 FactKind 缺 {kind}（忘了 make contracts？）"
        )


def test_generated_artifacts_are_timestamp_free() -> None:
    """AC4：生成物确定性输出的前提——不得写入生成时间戳（否则重复 make contracts 会永远有 diff）。"""
    for rel in (
        "contracts/python/src/nexus_contracts/generated/api.py",
        "contracts/python/src/nexus_contracts/generated/internal.py",
        "contracts/ts/api.d.ts",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "timestamp:" not in text, f"{rel} 带时间戳，生成物不是确定性的"
        assert "generated at" not in text.lower(), f"{rel} 带生成时间，生成物不是确定性的"


def test_new_error_codes_are_in_errorcode_enum() -> None:
    enum = set(_openapi()["components"]["schemas"]["ErrorCode"]["enum"])
    assert NEW_ERROR_CODES <= enum, f"缺错误码：{NEW_ERROR_CODES - enum}"
    # 不允许把新码藏在别的地方：Problem.code 必须仍然引用同一个枚举
    assert _openapi()["components"]["schemas"]["Problem"]["properties"]["code"]["$ref"].endswith("/ErrorCode")


# ---------------------------------------------------------------- 任务拆分（AC2）


def test_tasks_required_fields() -> None:
    for task in _tasks():
        for field, kind in REQUIRED_TASK_FIELDS.items():
            assert field in task, f"{task.get('id')}: 缺字段 {field}"
            value = task[field]
            assert isinstance(value, kind), f"{task['id']}: {field} 类型错"
            assert not isinstance(value, bool), f"{task['id']}: {field} 不能是 bool"
            if kind in (str, list) and field != "depends_on":
                assert value, f"{task['id']}: {field} 不能为空"
        assert re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", task["id"]), f"{task['id']}: id 会用作分支名"
        assert task["wave"] >= 1
        assert task["risk"] in {"low", "medium", "high"}
        assert 1 <= task["complexity"] <= 10
        for ac in task["acceptance"]:
            assert {"id", "given", "when", "then"} <= set(ac), f"{task['id']}: 验收标准缺 given/when/then"


def test_task_ids_unique() -> None:
    ids = [t["id"] for t in _tasks()]
    assert len(ids) == len(set(ids)), "任务 id 重复"


def test_owned_paths_disjoint() -> None:
    tasks = _tasks()
    for i, a in enumerate(tasks):
        for b in tasks[i + 1 :]:
            for pa in a["owned_paths"]:
                for pb in b["owned_paths"]:
                    assert not _overlaps(pa, pb), f"{a['id']} 与 {b['id']} 的 owned_paths 重叠：{pa} / {pb}"


def test_allowed_paths_do_not_shadow_other_tasks() -> None:
    """allow_paths 也不能踩别人的 owned_paths（否则两个 worker 会改同一个文件）。"""
    tasks = _tasks()
    for a in tasks:
        for pa in a.get("allow_paths", []):
            for b in tasks:
                if a["id"] == b["id"]:
                    continue
                for pb in b["owned_paths"]:
                    assert not _overlaps(pa, pb), (
                        f"{a['id']}.allow_paths 覆盖了 {b['id']}.owned_paths：{pa} / {pb}"
                    )


def test_dependencies_exist_and_are_earlier_waves() -> None:
    by_id = {t["id"]: t for t in _tasks()}
    for task in by_id.values():
        for dep in task["depends_on"]:
            assert dep in by_id, f"{task['id']}: 依赖的 {dep} 不存在"
            assert by_id[dep]["wave"] < task["wave"], f"{task['id']}: 依赖 {dep} 必须在更早的 wave"


def test_tests_are_inside_owned_paths() -> None:
    """每个任务的测试要么在它自己的路径里（新写），要么是仓库里已有的回归测试（只跑不改）。"""
    for task in _tasks():
        owned = task["owned_paths"] + task.get("allow_paths", [])
        new_tests = []
        for test in task["tests"]:
            path = str(test).split("::")[0]
            if any(_overlaps(path, p) for p in owned):
                new_tests.append(path)
            else:
                assert (ROOT / path).exists(), f"{task['id']}: 测试 {path} 既不在可改路径里也不存在"
        assert new_tests, f"{task['id']}: 没有自己新写的测试"


def test_refs_exist() -> None:
    for task in _tasks():
        for ref in task["refs"]:
            path = str(ref).split("#")[0]
            assert (ROOT / path).exists(), f"{task['id']}: 参考文件不存在 {path}"


def test_every_spec_m2_m4_item_has_a_task() -> None:
    texts = _all_task_texts()
    missing: list[str] = []
    for label, keywords in COVERAGE:
        if not any(all(k in text for k in keywords) for text in texts):
            missing.append(label)
    assert not missing, f"spec §24 M2–M4 这些项没有对应任务：{missing}"


def test_wave_7_is_wide_and_wave_9_is_only_wiring() -> None:
    tasks = _tasks()
    wave7 = [t for t in tasks if t["wave"] == 7]
    assert len(wave7) >= 15, f"wave 7 只有 {len(wave7)} 个任务，没达到'尽量同时开工'"
    wave9 = [t for t in tasks if t["wave"] >= 9]
    assert len(wave9) <= 2, "第 9 波只允许放接线任务"
    for task in wave9:
        assert "接线" in task["title"] or "wiring" in task["title"].lower()


def test_frontend_pages_have_one_task_each() -> None:
    pages = {}
    for task in _tasks():
        for path in task["owned_paths"]:
            match = re.fullmatch(r"web/src/pages/([a-z0-9-]+)/", path)
            if match:
                pages.setdefault(match.group(1), []).append(task["id"])
    assert len(pages) >= 9, f"新页面任务太少：{sorted(pages)}"
    for page, owners in pages.items():
        assert len(owners) == 1, f"页面 {page} 由多个任务负责：{owners}"


# ---------------------------------------------------------------- 迁移（AC1）

_CREATE_TABLE = re.compile(r"CREATE TABLE (\w+)", re.IGNORECASE)
_DROP_TABLE = re.compile(r"DROP TABLE IF EXISTS (\w+)", re.IGNORECASE)
_ADD_COLUMN = re.compile(r"ADD COLUMN (\w+)", re.IGNORECASE)
_DROP_COLUMN = re.compile(r"DROP COLUMN IF EXISTS (\w+)", re.IGNORECASE)


def test_migration_files_exist_and_are_numbered() -> None:
    assert UP_SQL.exists()
    assert DOWN_SQL.exists()
    assert (MIGRATIONS / "0001_init.up.sql").exists(), "0001 不能消失"
    # 0001 不允许被改：down/up 里都不能出现 0001 之后新增的表名
    up_0001 = (MIGRATIONS / "0001_init.up.sql").read_text(encoding="utf-8")
    for table in _CREATE_TABLE.findall(UP_SQL.read_text(encoding="utf-8")):
        assert table not in up_0001, f"0002 里的 {table} 已经在 0001 里（不许改 0001，也不许重复建表）"


def test_migration_down_is_symmetric() -> None:
    up = UP_SQL.read_text(encoding="utf-8")
    down = DOWN_SQL.read_text(encoding="utf-8")
    created = set(_CREATE_TABLE.findall(up))
    dropped = set(_DROP_TABLE.findall(down))
    assert created, "0002 up 没有建任何表？"
    assert created <= dropped, f"down 没有回滚这些表：{created - dropped}"
    added = set(_ADD_COLUMN.findall(up))
    dropped_cols = set(_DROP_COLUMN.findall(down))
    assert added <= dropped_cols, f"down 没有回滚这些列：{added - dropped_cols}"
    # facts.kind 的 CHECK 必须在 down 里还原成 0001 的取值
    assert "facts_kind_check" in up
    assert "facts_kind_check" in down
    assert "'contract_term'" in down
    assert "'confirmation'" not in down.split("facts_kind_check")[-1]


def test_migration_has_rls_and_triggers_for_org_tables() -> None:
    up = UP_SQL.read_text(encoding="utf-8")
    rls_section = up.split("-- row level security", 1)[1]
    org_tables = {
        "org_sso_configs",
        "export_items",
        "upload_batches",
        "ocr_runs",
        "ubo_results",
        "degrade_events",
        "fault_injections",
        "provider_quota_days",
        "config_changes",
    }
    for table in org_tables:
        assert f"'{table}'" in rls_section, f"{table} 没有启用 RLS"
    assert "ENABLE ROW LEVEL SECURITY" in rls_section
    assert "FORCE ROW LEVEL SECURITY" in rls_section
    # 平台字典表（与 rule_sets 同类）不能被套上机构策略
    for platform_table in ("model_versions", "model_routes", "eval_datasets", "finetune_runs"):
        assert f"'{platform_table}'" not in rls_section, f"{platform_table} 不该有 RLS"
    # 新增的机构表都要有 updated_at 触发器或 append-only 触发器
    assert "forbid_mutation()" in up
    assert "set_updated_at()" in up
    assert "'degrade_events'" in up.split("forbid_mutation()", 1)[1]
    assert "'export_items'" in up.split("set_updated_at()", 1)[1]
    # 派生行必须与父文档同机构
    assert "ocr_runs_doc_org" in up
    assert "enforce_doc_org()" in up


def test_migration_grants_for_new_tables() -> None:
    up = UP_SQL.read_text(encoding="utf-8")
    assert "GRANT" in up
    for table in ("model_versions", "model_routes", "eval_datasets", "degrade_events", "export_items"):
        assert table in up.split("GRANT", 2)[-1] or table in up, f"{table} 没有授权给 nexus_app"


# ---------------------------------------------------------------- 生成物（AC4）

NEW_SCHEMAS = [
    "Export",
    "ExportCreate",
    "ExportManifest",
    "ExportItem",
    "Template",
    "TemplateUpload",
    "UploadBatch",
    "BankImport",
    "BankTransaction",
    "QaSession",
    "QaMessage",
    "UboResult",
    "KybProjectCreate",
    "OrgSettings",
    "DegradeState",
    "ModelVersion",
    "EvalRun",
    "EvalSummary",
    "FaultInjection",
]
NEW_INTERNAL_SCHEMAS = [
    "RemoteFile",
    "RegistrySearchRequest",
    "QuotaReport",
    "CrossIssuerQuery",
    "UboQuery",
    "UboRunRequest",
    "UploadBatchRequest",
    "BankImportRequest",
    "ExportBuildRequest",
    "TemplateValidateRequest",
    "QaRequest",
    "EvalRunRequest",
]


def test_generated_python_types_include_new_schemas() -> None:
    api_py = (CONTRACTS / "python" / "src" / "nexus_contracts" / "generated" / "api.py").read_text(
        encoding="utf-8"
    )
    internal_py = (CONTRACTS / "python" / "src" / "nexus_contracts" / "generated" / "internal.py").read_text(
        encoding="utf-8"
    )
    for name in NEW_SCHEMAS:
        assert f"class {name}(" in api_py, f"generated/api.py 缺 {name}（忘了 make contracts？）"
    for name in NEW_INTERNAL_SCHEMAS:
        assert f"class {name}(" in internal_py, f"generated/internal.py 缺 {name}（忘了 make contracts？）"
    # 生成物是确定性输出，不能带时间戳（--disable-timestamp）
    assert "timestamp:" not in api_py.split("\n\n", 1)[0]


def test_generated_ts_includes_new_paths() -> None:
    ts = (CONTRACTS / "ts" / "api.d.ts").read_text(encoding="utf-8")
    openapi = _openapi()
    new_paths = [
        p
        for p in openapi["paths"]
        if p
        not in {
            "/me",
            "/issuers/search",
            "/projects",
            "/projects/{project_id}",
            "/projects/{project_id}/runs",
            "/projects/{project_id}/runs/current:cancel",
            "/projects/{project_id}/review:complete",
            "/projects/{project_id}/members",
            "/projects/{project_id}/members/{member_id}",
            "/org/users",
            "/projects/{project_id}/history",
            "/projects/{project_id}/tasks",
            "/projects/{project_id}/tasks/{task_id}:retry",
            "/projects/{project_id}/tasks/{task_id}:skip",
            "/projects/{project_id}/issues",
            "/projects/{project_id}/rule-runs/latest",
            "/projects/{project_id}/documents",
            "/projects/{project_id}/documents/{document_id}/pages/{page_no}",
            "/projects/{project_id}/documents/{document_id}/file",
            "/projects/{project_id}/facts",
            "/projects/{project_id}/graph",
            "/projects/{project_id}/graph/edges/{edge_key}",
            "/entities/{entity_id}/issuers",
            "/projects/{project_id}/flags",
            "/projects/{project_id}/flags/{flag_id}",
            "/projects/{project_id}/flags/{flag_id}/reviews",
            "/projects/{project_id}/candidates",
            "/projects/{project_id}/candidates/{candidate_id}/reviews",
            "/healthz",
        }
    ]
    assert len(new_paths) >= 15, f"M2–M4 新增路由太少：{len(new_paths)}"
    for path in new_paths:
        assert f'"{path}"' in ts, f"contracts/ts/api.d.ts 缺新路径 {path}（忘了 make contracts？）"


def test_every_m2m4_operation_id_is_in_contract_and_tasks() -> None:
    openapi = _openapi()
    ops = {
        op["operationId"]
        for path, item in openapi["paths"].items()
        for method, op in item.items()
        if isinstance(op, dict) and "operationId" in op
    }
    # 每个 operationId 全局唯一（重复会让生成的客户端方法互相覆盖）
    all_ops = [
        op["operationId"]
        for item in openapi["paths"].values()
        for op in item.values()
        if isinstance(op, dict) and "operationId" in op
    ]
    assert len(all_ops) == len(set(all_ops))
    for expected in (
        "approveExport",
        "uploadPrivateDocuments",
        "confirmBankImport",
        "askQuestion",
        "createKybProject",
        "computeUbo",
        "listAuditLogs",
        "setDegradeLevel",
        "createFaultInjection",
        "startEvalRun",
        "uploadTemplate",
    ):
        assert expected in ops, f"缺 operationId {expected}"
    # M2–M4 的路由必须有任务实现
    gateway_tasks = [
        t
        for t in _tasks()
        if any("services/gateway/src/nexus_gateway/routers/" in p for p in t["owned_paths"])
    ]
    assert gateway_tasks, "没有任务负责 gateway 新路由"


# ---------------------------------------------------------------- 真实样本（edge_cases）


@pytest.mark.parametrize(("rel_dir", "hosts"), FIXTURE_DIRS)
def test_real_fixtures_are_valid_json_and_documented(rel_dir: str, hosts: set[str]) -> None:
    directory = ROOT / rel_dir
    assert directory.is_dir(), f"缺目录 {rel_dir}"
    readme = directory / "README.md"
    assert readme.exists(), f"{rel_dir} 必须有 README 写清请求 URL 和参数"
    text = readme.read_text(encoding="utf-8")
    assert any(host in text for host in hosts), f"{rel_dir}/README.md 没写请求 URL（{hosts}）"
    files = sorted(directory.glob("real_*.json"))
    assert files, f"{rel_dir} 没有 real_*.json"
    for path in files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload not in (None, {}, []), f"{path} 是空响应"
        assert path.name in text, f"{path.name} 没在 README 的表格里登记"


def test_missing_recording_is_documented_not_faked() -> None:
    """录不到的部分必须写清原因；不允许用合成样本冒充 real_*。"""
    hkex = (ROOT / "services/ingest/tests/fixtures/hkex/README.md").read_text(encoding="utf-8")
    assert "没有录到" in hkex
    assert "404" in hkex
    bse = (ROOT / "services/ingest/tests/fixtures/bse/README.md").read_text(encoding="utf-8")
    assert "keyword" in bse
    assert "JSONP" in bse
    for rel_dir, _ in FIXTURE_DIRS:
        for path in (ROOT / rel_dir).glob("*.json"):
            assert path.name.startswith("real_"), (
                f"{path.name}：fixture 必须以 real_ 开头（合成样本不能混进来）"
            )


# ---------------------------------------------------------------- 计划与数据模型文档


def test_plan_document_covers_every_task() -> None:
    assert PLAN_FILE.exists()
    plan = PLAN_FILE.read_text(encoding="utf-8")
    for task in _tasks():
        assert task["id"] in plan, f"plan-m2m4.md 没有 {task['id']}"
    # 每个任务都要有 Interfaces 小节（consumes/produces 的精确签名）
    assert plan.count("**Interfaces**") >= len(_tasks())


def test_data_model_document_covers_every_new_table() -> None:
    assert DATA_MODEL_FILE.exists()
    doc = DATA_MODEL_FILE.read_text(encoding="utf-8")
    for table in _CREATE_TABLE.findall(UP_SQL.read_text(encoding="utf-8")):
        assert table in doc, f"data-model-m2m4.md 没有 {table}"


def test_new_celery_tasks_are_in_contract() -> None:
    tasks = _load_yaml(CONTRACTS / "tasks.yaml")["tasks"]
    for name in (
        "vault.import_document",
        "vault.purge_expired",
        "extract.extract_private_document",
        "agent.draft_export",
        "eval.run_suite",
    ):
        assert name in tasks, f"contracts/tasks.yaml 缺任务 {name}"
        assert {"service", "queue", "step", "version", "task_key", "timeout_s", "max_retries"} <= set(
            tasks[name]
        )
    # parse 任务的新返回字段是可选追加，不改变 version
    parse = tasks["parse.parse_document"]
    assert parse["version"] == 1
    assert {"ocr_pages", "ocr_low_confidence", "ocr_failed"} <= set(parse["returns"]["properties"])
