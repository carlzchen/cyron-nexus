# 评测数据集（E1–E10）

`eval/datasets/<suite>/<version>/` 是评测的**唯一事实来源**。每个版本目录只有两个文件：

```
eval/datasets/E2/2026-10/
├── cases.jsonl   # 每行一个 case
└── meta.json     # suite/version、计数、公司范围、来源、许可、整理人、诚实说明
```

评测执行器（`eval/harness/`，T61）按 suite + version 加载这两个文件；`eval_runs.dataset_version`
存的就是这里 `<version>` 目录名（当前全部为 `2026-10`）。**数据集本体不进数据库。**

## 1. case schema

`cases.jsonl` 每行一个 JSON 对象，禁止空行：

| 字段 | 类型 | 说明 |
|---|---|---|
| `case_key` | string | 同一 suite 内唯一；建议 `<suite>-<公司键>-<序号>` |
| `input` | object | 给 runner 的输入（公司键、文档 URL、字段名、场景参数……） |
| `expected` | object \| null | 金标准。**已标注**的 case 必须有非空对象；`pending` 必须为 `null` |
| `negative` | bool | true = 负样本（应判定为“无关联/未找到/不合并”等） |
| `tags` | string[] | 非空、去重；用于分桶统计 |
| `pending` | bool（可选） | true = 还没标注，**不进入指标**；缺省 false |
| `note` | string（可选） | 只给人看，runner 忽略 |

`pending` 的语义是“结构完整、期望值待补”，不是“负样本”。不要用 `expected: {}` 或
`expected: null` 假装标注；也不要把待标注行删掉——保留 shell 才能看到覆盖缺口。

## 2. meta schema

| 字段 | 说明 |
|---|---|
| `suite` / `version` | 必须与目录名一致；suite ∈ E1–E10，version 形如 `2026-10` |
| `status` | `annotated_case_count == 0` 时为 `pending`，否则 `ready` |
| `case_count` | `cases.jsonl` 的总行数（含 pending） |
| `annotated_case_count` / `pending_case_count` | 已标注 / 待标注行数 |
| `positive_count` / `negative_count` | 全部行按 `negative` 布尔值计数 |
| `scored_positive_count` / `scored_negative_count` | **只数已标注行**，指标分母以此为准 |
| `company_scope` | 本数据集涉及的公司键；E3/E4 的划分在测试里断言无交叉 |
| `source` | `{kind, description, retrieved_at, items[]}`；`items[]` 每项至少有一个 `url`/`path`/`request`/`retrieval` |
| `license` / `curator` / `note` | 许可、整理人、诚实说明（必填） |
| `synthetic` | `{is_synthetic: true|false|"partial", how_obtained, ...}`；E9 必须额外有 `seed`、`generator`、`manifest` |
| `metrics` | 该 suite 的指标名，与 `planning/spec.md` §21 对应 |
| `config`（可选） | E4 的模型对比配置、E8 的 JMeter 参数等 |

计数、`status`、case 的 `pending/expected` 一致性全部由测试强制。**改完数据必须同步改 meta 计数**，
测试不会替你算。

## 3. 当前数据集

| suite | 内容 | 总行数 | 已标注 | 状态 | 真实/合成 |
|---|---|---:|---:|---|---|
| E1 | 关联方识别（问询函关联关系） | 20 | 0 | pending | 10 家公开来源；20 条空壳，**未伪造标注** |
| E2 | 事实抽取（10 份港股招股书） | 200 | 20 | ready | 20 条真实抽取（10 正/10 负）；180 条 pending |
| E3 | 实体消解（100 对） | 100 | 100 | ready | 合成：同名不同人/简称全称/曾用名/环形持股各 25 |
| E4 | 抽取模型对比（E2 同数据） | 20 | 20 | ready | 由 E2 的 20 条金标准派生 |
| E5 | 港股基石（20 份招股书） | 20 | 0 | pending | 公开招股书入口；逐条人工核对待补 |
| E6 | KYB（合成结构 + GLEIF） | 7 | 7 | ready | 5 条合成已知答案 + 2 条 GLEIF 真实记录 |
| E7 | 降级（故障注入） | 8 | 8 | ready | 由 spec §17.3 / SC-5 推导的场景表 |
| E8 | 限流（JMeter 场景参数） | 6 | 6 | ready | 由 spec E8 / T59 限流设计推导 |
| E9 | 私有资料规则（T35 合成数据） | 280 | 0 | pending | 7 类模式 × 20 正 × 20 负；seed=42 |
| E10 | OCR（10 页 + 2 页合成合同） | 12 | 10 | ready | 10 页公开招股书文字层真实转录；2 页合成合同 pending |

### E1：怎么补标注（用户操作）

1. 打开 `meta.json → source.items[]`，按 `retrieval` 记录的公开入口找到每家公司的**审核问询函**与**回复**。
2. 对 `cases.jsonl` 里 `E1-<公司键>-positive` / `-negative` 两条空壳：
   - `input.inquiry_question` 填问询问题原文（可截取与关联方/其他利益安排相关的段落）；
   - `input.reply_excerpt` 填回复中的确认/排除原文；
   - `expected` 填 `{"related_party": true|false, "relation_type": "...", "quote": "...", "page": 12}`；
   - 删除 `pending` 字段，并把 `input.template_polarity` 改成你确认后的真实极性（如与模板不同，同时改
     `negative`）。
3. 如果要补第 11–20 家公司：在 `source.items[]` 与 `company_scope` 各加一项，再按同样模板加两条 case。
4. 更新 `meta.json` 的全部计数和 `status`（有已标注行就改 `ready`），然后跑测试。

**不要**为了让数据看起来完整而猜测“正样本/负样本”。问询函只代表监管关注点，召回率的含义是
“对监管关注点的召回”，不是全部真实关联——这一点必须保留在 README 与论文/简历表述里。

### E2：怎么补金标准

- 已标注的 20 条来自 `HKEX-108266`（華明電力裝備）的公开申请版本；正样本有 `page` + `quote`/`quote_lines`，
  负样本有 `page` + `absence_reason`（文件里确实没有该字段/被 `[編纂]`）。
- 其余 9 家 × 20 字段是 pending 空壳。逐字段从 PDF 抽取后填 `expected`，删除 `pending`，并更新计数。
- 字段列表固定为 `input.field` 的 20 个值；新增字段要同时给 10 家公司补齐，否则 `case_count` 会对不上。

### E3 / E4 的划分

- E3 的 `company_scope` 全部是 `SYN-E3-*` 合成公司；E4 的评测公司是 `HKEX-108266`，训练公司是 E2 其余 9 家。
- 测试断言：E3 ∩ E4 = ∅、E4 评测 ∩ E4 训练 = ∅、E3 ∩ E2 = ∅（spec §20 要求训练/评测按公司划分）。

### E5 / E9 / E10 的 pending

- E5：申请版本不一定披露基石名单；若确实没有，`expected` 写 `{"not_disclosed": true, "page": n}`，不要写空数组。
- E9：数据本体由 T35 生成器产出，不随仓库提交。命令：
  `python -m scripts.synthetic.generate --out DIR --seed 42 --patterns-per-type 20`。
  `case.input.manifest_glob` 用来把 case 对到 `scripts/synthetic/manifest.json` 的条目；**seed 必须与
  `meta.synthetic.seed` 一致**，否则测试失败。
- E10：10 页的 `expected.text_lines` / `tables` 已完成；扫描图片本身不随仓库分发，由同一份公开 PDF
  打印后扫描得到。2 页合成合同扫描待 T35 生成后补齐。

### E8 的 JMeter 计划

E8 的 case 只记录场景参数与期望（429 归属、`Retry-After`）。`.jmx` 计划属于 `eval/jmeter/`，不在本任务的
`owned_paths` 内，由后续任务落地；在 `.jmx` 就绪前，T61 可用内置并发脚本跑同一组参数。

## 4. 测试

```bash
uv run --all-packages --frozen pytest eval/tests/test_datasets.py
uv run --all-packages --frozen ruff check eval/datasets eval/tests/test_datasets.py
```

测试覆盖：

- AC1：每行 schema 校验、`case_key` 在同一 suite（跨版本）唯一；
- AC2：E1/E2 正负样本都存在、pending 显式标记且不进指标、计数与 `meta.json` 完全一致；
- AC3：E3/E4（以及 E2 训练集）的 `company_scope` 两两不交叉；
- AC4：每个 `meta.json` 都有来源、许可、整理人与“是否合成/如何取得”；数据里没有身份证号、手机号、
  银行账号等个人/私有资料；
- 边界：空数据集只允许 `status: pending` + `case_count: 0`；E9 缺 seed 必须失败；公开 URL 失效不影响测试。

## 5. 数据政策

- **不伪造**：外部文件（问询函、招股书、GLEIF）只记录公开来源与短引文；没标注就留 `pending`。
- **不联网**：CI 只校验结构与计数，不检查 URL 是否还能打开；失效链接请在 `source.items[].note` 说明。
- **不存个人资料**：不写身份证号、护照号、手机号、银行账号、个人住址。合成数据统一用 `SYN-` 前缀。
- 金额/比例在 JSON 里用字符串（`"0.30"`、`"552,922"`），不要用浮点数。
