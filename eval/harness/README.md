# 评测执行器（T61）

`eval/harness/` 是 E1–E10 的离线执行器：每个 suite 一个纯函数 runner，模型/外部依赖全部通过
`EvalPorts` 注入。CI 不联网、不接真 LLM、不读数据库；`services/agent/src/nexus_agent/eval_runner.py`
负责加载数据集、跑 runner、写 `eval_runs` / `eval_cases`。

## 1. 调用方式

```python
from eval.harness import EvalPorts, evaluate, load_dataset

dataset = load_dataset("E2", "2026-10")
result = evaluate(
    "E2",
    dataset.meta,
    dataset.cases,
    EvalPorts(extract=my_extract_port),  # port 返回 actual dict
    {"requested_by": "svc:eval"},
)
```

Celery 任务体 / 面板：

```python
from nexus_agent.eval_runner import run_suite

run_suite("E2", "2026-10", {"model_version_id": None}, ports=ports)
# -> {"run_id": "...", "suite": "E2", "status": "succeeded", "metrics": {...}, "cases": 20}
```

整条链永远返回 `status` ∈ `succeeded|failed`（`contracts/tasks.yaml#eval.run_suite`）。
数据集还没标注时 `metrics.suite_status == "skipped"`、`metrics.skipped == true`，不写任何
`eval_cases`，也不把指标写成 `0.0`。

### `EvalPorts`

| 字段 | suite | 返回 |
|---|---|---|
| `related_party` | E1 | `{"related_party": bool, "quote": str, "page": int}` |
| `extract` | E2 | `{"value": ..., "quote": str, "quote_verified": bool}` |
| `resolve` | E3 | `{"same_entity": bool}` |
| `model_compare` | E4 | `model_compare(case, model_code)`；返回 E2 的字段 + `cost_usd`、`latency_ms` |
| `hk_cornerstone` | E5 | `{"investors": [...]}` 或 `{"not_disclosed": true, "page": n}` |
| `ubo` / `registry` | E6 | UBO 列表 / `{"parent_lei": ..., "relationship": ...}` |
| `fault_inject` | E7 | `{"completion_rate": "1.0", "degrade_level": 3, "labels": {...}, "fallback": ...}` |
| `rate_limit` | E8 | `{"org_a_429": true, "code": "RATE_LIMITED", ...}` |
| `rules` | E9 | `{"hit": bool}` 或 `{"hits": ["PV-01"]}` |
| `ocr` | E10 | `{"text" / "text_lines": ..., "tables": [{"rows": n, "cols": m}], "confidence": 0.0-1.0}` |

端口缺失会抛 `MissingPort`，不会静默得 0 分。

## 2. 命令行

根 `Makefile` 是规划者所有的受保护文件，所以入口放在 `eval/scripts/Makefile`，命令与要求一致：

```bash
make -f eval/scripts/Makefile eval SUITE=E2 DATASET=2026-10 PORTS=my_project.eval_ports OUT=report.json
```

`PORTS` 是 `module[:factory]`，factory 返回 `EvalPorts`。报告是 JSON：

```json
{"generated_at": "...", "suite": "E2", "dataset_version": "2026-10",
 "run_id": "...", "status": "succeeded", "cases": 20, "metrics": {...}}
```

`make -f eval/scripts/Makefile eval SUITE=E2 DATASET=2026-10 PERSIST=0` 时不连数据库，仅用于冒烟。

E8 也可以从 JMeter JTL 导出直接算：

```python
from eval.harness import parse_jmeter_results, summarize_jmeter_results

summary = summarize_jmeter_results(parse_jmeter_results(jtl_text))
# {"per_org": {"org-a": {"total": ..., "too_many_requests": ...}}, "total_429": ...}
```

## 3. 指标与 SC 的对应

| 指标键 | suite | SC / 目标 |
|---|---|---|
| `precision` / `recall` | E1 | **SC-1**：问询函关联关系召回 ≥ 70%，精确率如实报告 |
| `quote_pass_rate` | E2 | **SC-2**：引用逐字校验通过率 ≥ 95% |
| `precision` / `recall` / `f1`（= `field_*`） | E2 | **SC-3**：字段级 F1 |
| `per_model.<code>.f1` / `f1` | E4 | **SC-3**：微调 Qwen3-1.7B 与 DeepSeek 差 ≤ 10 点 |
| `per_model.<code>.cost_per_document` / `cost_per_document` | E4 | **SC-4**：微调模型单篇成本 < DeepSeek 的 1/10 |
| `per_model.<code>.latency_ms` / `latency_ms` | E4 | E4 延迟对比（辅助信息） |
| `accuracy` / `record_recall` | E5 | E5 港股基石逐条核对 |
| `accuracy` / `ubo_accuracy` / `registry_accuracy` | E6 | E6 KYB 已知结构 + GLEIF 真实样本 |
| `completion_rate` / `degrade_label_accuracy` | E7 | **SC-5**：关闭 Neo4j/DeepSeek/reranker/企查查仍 100% 完成并正确标降级 |
| `accuracy` | E8 | E8 按机构 429 |
| `precision` / `recall` / `per_pattern` | E9 | E9 PV-01～PV-07 |
| `character_accuracy` / `table_structure_accuracy` / `low_confidence_pages` | E10 | E10 OCR |

所有比率都是十进制字符串（契约 `EvalMetric.value` 要求 string/null），不是 float。分母为 0
时值为 `null`，并在 `metrics.notes` 里说明原因——**绝不返回 `0.0`**。

### 混淆矩阵（E2/E4）

- 命中金标准（值相等）→ `tp`
- 预测了值但值不对 → 同时记 `fp` 和 `fn`（既错报又漏报，precision 与 recall 都下降）
- 金标准有值、实际没给 → `fn`
- 金标准为空、实际也没给 → `tn`

## 4. 数据集与划分

- 只读 `eval/datasets/<suite>/<version>/{meta.json,cases.jsonl}`，数据集是唯一事实来源。
- `pending: true` 的行是待标注空壳，**不进入指标**，也不写 `eval_cases`（该表 `expected NOT NULL`）。
- `meta.status == "pending"`（或没有任何已标注行）→ `SuiteResult.status = "skipped"`。
- E3/E4 在打分前断言公司 scope 无交叉：E3 合成公司 vs E4 评测/训练公司 vs E2 招股书公司；
  E4 的评测公司与训练公司也不交叉（`assert_dataset_splits`）。
- E4/E6 缺 `config.model_version_id` → `NexusError("VALIDATION_ERROR")`（HTTP 422）。
- 同一 suite 重复运行永远新增一条 `eval_runs`，不覆盖历史；`eval_runs` 里还检查同 suite 是否有
  未超时（7200s）的 `running` 行，有则 `409 EVAL_RUNNING`。

## 5. 测试

```bash
uv run --all-packages --frozen pytest eval/tests/test_harness.py -m "not integration"
uv run --all-packages --frozen ruff check eval/harness eval/scripts eval/tests/test_harness.py \
  services/agent/src/nexus_agent/eval_runner.py
```

`eval/tests/test_harness.py` 里带 `@pytest.mark.integration` 的用例用共享 `pg_urls` fixture 验证
`eval_runs` / `eval_cases` 真实落库；其余用例用 FakeLLM/固定端口，不需要 Docker。
