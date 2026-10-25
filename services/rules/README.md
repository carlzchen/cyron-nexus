# nexus-rules

确定性规则引擎。规则集从 `contracts/rulesets/*.yaml` 加载，用 `contracts/types/ruleset.schema.json` 校验后写入 `rule_sets`（同 code+version 已存在且 sha256 相同则跳过；sha256 不同 → 启动失败）。

## 实体集合（entity_set）

以项目为范围，从 `facts`（只取 verified / verified_fuzzy）和图谱计算：

| 集合 | 定义 |
|---|---|
| issuer | `projects.issuer_entity_id` |
| shareholders | `shareholder` 事实中 `company_name` 解析为发行人的 holder 实体（直接与间接），且持股比例 ≥ 规则集 `thresholds.shareholder_min_ratio`（比例缺失的保留） |
| officers | `officer` 事实中 `company_name` 为发行人或其子公司的人员 |
| disclosed_related_parties | `disclosed_related_party` 事实中的 party 实体 |
| controlled_by_controller | 图谱中实控人（`disclosed_related_party.relation_category = actual_controller`）经 HOLDS（比例 > 0.5）或 CONTROLS 可达的公司（≤3 跳） |
| issuer_side | issuer ∪ shareholders ∪ officers ∪ controlled_by_controller |
| customers | `top_customer` 的 counterparty 实体 |
| suppliers | `top_supplier` 的 counterparty 实体 |
| counterparties | customers ∪ suppliers |

## executor

| executor | 语义 |
|---|---|
| path | 对每个 target ∈ targets，调用 graph `/internal/graph/paths`（sources=sources 集合，targets=[target]，max_hops，rel_types，include_weak，exclude_entities=exclude_sets 的并集）。有路径即命中，取最短一条为 path；subject = 路径起点，object = target。`exclude_disclosed`：target ∈ disclosed_related_parties 时跳过。`only_weak_last_hop`：路径必须至少包含一条弱关系边。`target_min_share`：target 的 share 低于阈值（任一年度都低于）时跳过。 |
| pairwise_path | sources 内两两（a<b 去重）找路径，exclude_disclosed 时排除两者存在 concert_party 或任一为 disclosed_related_party 的组合。 |
| fact_filter | 遍历 kind（`a|b` 表示多个 kind）的事实，按 where 过滤（点号表示嵌套字段；十进制字符串按 Decimal 比较；eq/in/gte/lte）。object = object_field 对应的实体。 |
| overlap | left ∩ right 的实体直接命中；same_controller_hops > 0 时，left 与 right 中经 CONTROLS 或 HOLDS(>0.5) 在 N 跳内指向同一控制方的成对实体也命中。 |
| officer_concurrent_post | officer 事实的 concurrent_posts.org_name 经实体消解后属于 post_targets 任一集合即命中。 |

## 数据要求（requires_all / requires_any / allow_empty）

- `requires_all` 中任一 kind 在本项目没有 verified/verified_fuzzy 事实 → 整条规则输出一条 data_insufficient（`missing_requirements` 列出缺失项）。
- `requires_any` 全部缺失 → 同上。
- `allow_empty` 中的 kind 缺失表示"确实没有"（如没有一致行动人、没有持股平台），规则视为未命中，**不**产生 data_insufficient。
- `per_target_data_check: true`：对每个 target，若 target 一侧没有任何 HOLDS / DIRECTOR_OF / EXECUTIVE_OF / LEGAL_REP_OF / SUPERVISOR_OF 边（即没有股权或任职数据），该 target 不做路径判定，计入 coverage 的 data_insufficient；全部 target 都无数据时输出一条 data_insufficient 红旗（missing_requirements = [counterparty_side_data]）。

## 覆盖率（coverage，写入 rule_runs.coverage，经 GET /projects/{id}/rule-runs/latest 展示）

每条规则：`targets`（被检查对象数）、`targets_with_data`、`hits`、`data_insufficient`、`layers`（命中路径和被检查 target 的边来源 provider 计数）。

## 跨规则去重

`exclude_if_hit_by: [CN-01]`：本次运行中 (subject, object) 已被列出的规则命中时，本规则不再为这一对生成红旗。执行顺序按 YAML 中的顺序。

## detail 占位符

| 规则 | detail 内容 |
|---|---|
| CN-01 / CN-02 / CN-08 / CN-09 | 路径的文字描述，例如"甲 持股 35% → 乙；乙 担任 董事 → 丙"；CN-02 前面加占比（如"18.2%（2024 年）"） |
| CN-03 | "2024 年交易金额 1,234.56 万元，占比 3.1%"（金额和占比都有时都写） |
| CN-04 | "2023 年客户（金额）/ 2024 年供应商（金额）" |
| CN-10 | 原文职务文本 |
| CN-11 | 载体类型中文名：信托 / 员工持股平台 / 有限合伙 / 资管产品 |

## 关系强弱

SAME_PERSON、SAME_COMPANY（复核确认后产生）是**强关系**，参与 include_weak=false 的路径判定。POSSIBLY_SAME_* 是弱关系。

## data_insufficient 红旗

severity 固定为 `info`（不继承规则严重度），dedupe_key = `<rule_id>:-:-`，subject/object 为空，explanation 为"数据不足，无法判定：缺少 <missing_requirements 中文名>"。复核时需要 acknowledge。

## 输出

每次命中写一条 flags（dedupe_key = `<rule_id>:<subject>:<object>`，upsert）；`requires` 中的数据缺失时写 outcome = data_insufficient（subject/object 为空，dedupe_key = `<rule_id>:-:-`）。`explanation` 中的占位符用实体名称和 detail 填充。不再命中的旧红旗按 data-model.md#flags 处理。
