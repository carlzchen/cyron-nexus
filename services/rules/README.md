# nexus-rules

确定性规则引擎。规则集从 `contracts/rulesets/*.yaml` 加载，用 `contracts/types/ruleset.schema.json` 校验后写入 `rule_sets`（同 code+version 已存在且 sha256 相同则跳过；sha256 不同 → 启动失败）。

## 实体集合（entity_set）

以项目为范围，从 `facts`（只取 verified / verified_fuzzy）和图谱计算：

| 集合 | 定义 |
|---|---|
| issuer | `projects.issuer_entity_id` |
| shareholders | `shareholder` 事实中 `company_name` 解析为发行人的 holder 实体（直接与间接） |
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

## 输出

每次命中写一条 flags（dedupe_key = `<rule_id>:<subject>:<object>`，upsert）；`requires` 中的数据缺失时写 outcome = data_insufficient（subject/object 为空，dedupe_key = `<rule_id>:-:-`）。`explanation` 中的占位符用实体名称和 detail 填充。不再命中的旧红旗按 data-model.md#flags 处理。
