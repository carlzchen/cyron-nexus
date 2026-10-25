# 数据模型

> 对应 spec v1.1。迁移：`db/migrations/0001_init.up.sql` / `0001_init.down.sql`（已在 pgvector/pgvector:pg16 上实测 up → down → up，并验证 RLS 隔离、部分唯一索引、只插入触发器）。
> **字段的完整定义（类型、CHECK、默认值）以迁移 SQL 为准**；本文档说明每张表的用途、语义、键、索引服务的查询、状态转换和并发方案。worker 写 ORM 模型时两者必须一致，发现不一致写进 `.pipeline/blocked.md`。

## 约定

| 项 | 约定 |
|---|---|
| 数据库 | PostgreSQL 16 + pgvector（`vector`）+ pgcrypto（只用 `gen_random_uuid()`） |
| 迁移 | 纯 SQL 文件 + `nexus-common` 里的简单 runner（阶段 3 实现）；文件名 `NNNN_name.up.sql` / `.down.sql`；永远新增，不改已合并的迁移 |
| 命名 | 表名复数蛇形，字段蛇形；外键 `<表单数>_id` |
| 主键 | `uuid DEFAULT gen_random_uuid()`。理由：ID 对外暴露在 API 和底稿 manifest 里，多个服务（worker）会各自生成记录，uuid 不需要中心序列，也不泄露数量 |
| 时间 | `timestamptz`，存 UTC；纯日期（发布日期、`as_of`）用 `date` |
| 金额 | `numeric(20,2)` + 币种 `char(3)`（ISO 4217）。**禁止浮点**。事实 `payload` 里的金额以字符串存十进制，并保留原始单位文本（见 contracts/types） |
| 比例 | 0–1 的 `numeric(9,6)`，在 jsonb 里同样用字符串 |
| 审计字段 | 实体表和派生表都有 5 个：`created_by`、`updated_by`、`created_at`、`updated_at`、`is_deleted`（smallint 0/1）。`updated_at` 由触发器 `set_updated_at()` 维护 |
| 只插入表 | 流水/日志表只有 `created_by`、`created_at`，由触发器 `forbid_mutation()` 禁止 UPDATE 和 DELETE（满足"不可删除"） |
| actor 格式 | `created_by` / `updated_by` 为文本：`user:<users.id>` 或 `svc:<服务名>`（如 `svc:extract-worker`） |
| 软删除 | 所有带 `is_deleted` 的表：查询默认加 `is_deleted = 0`，由 `nexus-common` 的 repository 基类统一实现；业务唯一约束都是 `WHERE is_deleted = 0` 的部分唯一索引 |
| 状态字段 | `text` + CHECK 列出全部取值，转换规则见各表 |
| 机构隔离 | 见下节 |

### 机构隔离（RLS）

- 应用连接使用**非 owner、非 superuser** 的角色 `nexus_app`；迁移用 owner 角色执行。
- 每个事务开始时执行 `SET LOCAL app.org_id = '<org uuid>'`（由 `nexus-common` 的 session 工厂完成，不允许业务代码直接拿连接）。函数 `app_org_id()` 读取它。
- **严格机构表**（policy：`org_id = app_org_id()`）：org_settings、users、project_groups、project_group_members、projects、project_members、project_status_history、project_documents、pipeline_tasks、extraction_runs、entity_links、rule_runs、flags、reviews、exports、qa_sessions、qa_messages、bank_accounts、bank_imports、bank_transactions。
- **公开 + 本机构表**（读：`org_id IS NULL OR org_id = app_org_id()`；**写**：`org_id IS NOT DISTINCT FROM app_org_id()`——机构会话只能写本机构行，平台会话（未设置 app.org_id）只能写公开行；review S3）：documents、pages、sections、doc_tables、chunks、facts、entities、entity_aliases、entity_candidates、graph_edges、registry_facts、dd_templates、bank_statement_mappings。`org_id IS NULL` 表示来自公开资料。**公开文档的解析、抽取、建图一律在平台会话中执行**（actor 为 `svc:*`）。
- **计量和审计**（provider_calls、audit_logs）：`org_id IS NOT DISTINCT FROM app_org_id()`。
- **不启用 RLS**：orgs、rule_sets（应用只读，规则集由 bootstrap 写入）、eval_runs、eval_cases。
- 全部 RLS 表 `FORCE ROW LEVEL SECURITY`，表 owner `nexus_owner` 不是 superuser（review S2）。
- 触发器：pages、sections、doc_tables、chunks、facts 的 org_id 必须等于父文档；graph_edges、entity_candidates、registry_facts 涉及私有实体时 org_id 必须等于该实体所属机构。
- 授权最小化：nexus_app 对 orgs、rule_sets 只读；对只插入表只有 SELECT、INSERT；对 schema_migrations 无权限。
- 没有设置 `app.org_id` 的连接在严格机构表上看到 0 行（已实测）。
- 派生表（pages、sections、doc_tables、chunks、facts）的 `org_id` 必须等于其 `documents.org_id`；写入方负责拷贝，数据库触发器 `enforce_doc_org` 兜底。

## ER 图

```mermaid
erDiagram
  orgs ||--|| org_settings : has
  orgs ||--o{ users : employs
  orgs ||--o{ project_groups : has
  project_groups ||--o{ project_group_members : has
  users ||--o{ project_group_members : joins
  project_groups ||--o{ projects : owns
  projects ||--o{ project_members : has
  users ||--o{ project_members : is
  projects ||--o{ project_status_history : logs
  projects ||--o{ project_documents : uses
  documents ||--o{ project_documents : "used by"
  documents ||--o{ pages : has
  documents ||--o{ sections : has
  sections ||--o{ sections : parent
  documents ||--o{ doc_tables : has
  documents ||--o{ chunks : has
  projects ||--o{ pipeline_tasks : runs
  projects ||--o{ extraction_runs : runs
  extraction_runs ||--o{ facts : produces
  documents ||--o{ facts : "quoted in"
  entities ||--o{ facts : "subject/object"
  entities ||--o{ entity_aliases : has
  entities ||--o{ entity_candidates : "a/b"
  entity_candidates ||--o{ entity_links : "confirmed as"
  reviews ||--o| entity_links : authorizes
  entities ||--o{ registry_facts : has
  entities ||--o{ graph_edges : "src/dst"
  rule_sets ||--o{ rule_runs : used
  projects ||--o{ rule_runs : runs
  rule_runs ||--o{ flags : produces
  projects ||--o{ reviews : has
  dd_templates ||--o{ exports : renders
  projects ||--o{ exports : has
  projects ||--o{ qa_sessions : has
  qa_sessions ||--o{ qa_messages : has
  projects ||--o{ bank_accounts : has
  bank_accounts ||--o{ bank_transactions : has
  bank_imports ||--o{ bank_transactions : imports
  documents ||--o| bank_imports : "parsed as"
  bank_statement_mappings ||--o{ bank_imports : maps
  eval_runs ||--o{ eval_cases : has
```

## 表

### orgs
- 类型：实体表　软删除：是　RLS：否
- 用途：机构（数据隔离边界）。story：US-13、US-14
- `code`：机构短码（小写字母数字和连字符），在 Keycloak 中作为 `org_code` claim；未删除时唯一。
- `kind`：broker / law_firm / audit_firm / bank / payment / pe_vc / other，决定默认底稿模板。
- 索引：`orgs_code_uq`（gateway 按 token 中的 `org_code` 查机构）。

### org_settings
- 类型：配置表（每机构一行）　软删除：是　写入者：`org_admin`
- 用途：机构级业务策略。story：US-23 AC3、US-15
- `allow_cloud_llm_for_private`：默认 false；为 true 时私有资料才允许路由到 DeepSeek。修改必须写 audit_logs。
- `private_retention_days`：私有资料保留期限（1–3650），到期物理删除 MinIO 原件并软删除派生行。
- `rule_threshold_overrides`：`{"<rule_id>": {"<threshold>": "<value>"}}`，覆盖规则 YAML 的默认阈值（Nacos 管全局默认，本表管机构覆盖）。
- 外键：org_id → orgs CASCADE（机构删除时设置一起删）。

### users
- 类型：实体表　软删除：是
- 用途：用户镜像（身份在 Keycloak，本表用于外键和显示）。首次登录时由 gateway 按 `keycloak_sub` upsert。story：US-13
- 角色**不存本表**，每次从 token 读取（Keycloak 是唯一来源）。
- `email` 存小写；`(org_id, email)` 和 `keycloak_sub` 未删除时唯一。
- 外键：org_id → orgs RESTRICT（有用户的机构不能删）。

### project_groups
- 类型：实体表　软删除：是
- 用途：项目组（信息隔离墙的单位，ABAC P2）。`(org_id, code)` 唯一。

### project_group_members
- 类型：关联表（user × group）　软删除：是
- 唯一：`(group_id, user_id)`；外键两端 CASCADE（组或用户删除，成员关系随之失效）。
- 索引：`pgm_user_idx` 服务于"取当前用户所属项目组"（gateway 每次请求构造 ABAC 输入，结果在 Redis 缓存 60 秒）。

### entities
- 类型：实体表　软删除：是　RLS：公开 + 本机构
- 用途：图谱节点的规范 ID；Neo4j 节点的 `id` 属性等于本表 `id`。story：US-04、US-06、US-09、US-18
- `org_id`：NULL = 来自公开资料；来自私有资料（如流水对手方、走访受访人）的实体必须带 org_id。
- `kind`：company / person / trust / fund。
- 唯一编号：`uscc`、`hk_cr_no`、`lei` 各自在**同一可见域**内部分唯一（`COALESCE(org_id, 零 uuid)` + 编号），避免私有实体占用公开编号、跨机构探测（review S4）。实体消解时先查公开实体，存在则关联，不新建私有副本。**公司合并只能靠这三个编号**（spec 第 12 节）。
- `person_scope_key`：人员的消解范围，取值为发行人键（如 `sse:002156`）；`(person_scope_key, name)` 唯一，即同一发行人范围内同名视为同一人，跨发行人不合并。公司该字段必须为 NULL；人员不得有公司编号（CHECK）。
- `attrs`：`{"established_on": "YYYY-MM-DD", "registered_address": "...", "registered_capital": "...", "status": "存续|注销|吊销|...", "deregistered_on": ...}`，键名在 contracts/types 定义。
- 无编号的公司：每个"文档 + 名称"组合各一个实体，同名候选进 entity_candidates。

### entity_aliases
- 类型：实体表　软删除：是　RLS：公开 + 本机构
- 用途：全称、简称（招股书释义表）、曾用名、英文名；实体消解和主体识别（US-12）查这里。
- 唯一：`(entity_id, alias)`；索引 `entity_aliases_alias_idx` 服务于按名称查实体。
- `source_fact_id` → facts SET NULL（事实被删，别名保留）。

### projects
- 类型：实体表　软删除：是
- 用途：一个尽调项目。story：US-01、US-02、US-08、US-10、US-18
- `issuer_key`：`<exchange>:<external_ref>`（如 `sse:002156`），KYB 为 `kyb:<uscc>`；`(org_id, issuer_key)` 未删除时唯一 → 重复新建返回 409（US-01 AC2，已实测）。
- `scenario` 与 `exchange`：`kyb` 时 exchange 必须为空，其余必须有值（CHECK）。
- `confidentiality`：normal / restricted（ABAC P3、P5）。
- `degraded_level`：本项目已执行步骤中出现过的最高降级等级。
- `completeness`：complete / incomplete（有缺失文件、失败或跳过的按文档任务）。
- `current_run_no`：最近一次运行号。
- 外键：group_id → project_groups RESTRICT（组下有项目不能删组）；issuer_entity_id → entities RESTRICT。
- 索引：`projects_group_idx` 服务于 `GET /projects`（按项目组过滤、按更新时间倒序）。
- **状态转换**（只能由 agent/编排层通过条件更新推进，见并发节）：

```
created → ingesting → parsing → extracting → enriching → graphing → ruling → reviewing → drafting → done
任何非终态 → partial（有步骤失败但已完成部分可用）→ 可从 partial 重新进入失败的那一步
任何非终态 → failed（不可继续）
reviewing ← ruling（复核确认疑似同一人后重跑受影响规则：reviewing → ruling → reviewing）
done → ruling（上传新的私有资料后重跑 cn_private：done → ruling → reviewing → drafting → done）
```

每次转换写一行 project_status_history。

### project_runs
- 类型：实体表　软删除：是
- 用途：每次运行一行（`run_no` 从 1 递增，等于 projects.current_run_no）。状态：running → interrupted（停在复核）→ succeeded；running/interrupted → cancelled / failed。
- 唯一：`(project_id, run_no)`；每个项目最多一个 running/interrupted（部分唯一索引）→ 并发发起运行时第二个插入失败，返回 409 PIPELINE_RUNNING。
- `degrade_reasons`：`[{level, component, reason, at}]`，供 GET /projects/{id}/issues 展示。

### project_members
- 类型：关联表（project × user × 角色）　软删除：是
- 用途：项目成员和**复核人名单**（ABAC P3、P4、P5）。`member_role`：analyst / reviewer。唯一：`(project_id, user_id, member_role)`。
- 外键两端 CASCADE。

### project_status_history
- 类型：只插入表
- 用途：项目状态变更历史（US-22）。索引 `(project_id, created_at)` 服务于项目时间线。

### documents
- 类型：实体表　软删除：是　RLS：公开 + 本机构
- 用途：所有文件的元数据（文件本体在 MinIO，`object_key` 指向它）。story：US-02、US-23
- `source`：sse / szse / bse / hkex / upload。CHECK：upload ⇔ org_id 非空（公开文档不属于任何机构，上传资料必须属于一个机构）。
- `doc_type`：见 SQL 取值表；`bank_statement`、`contract`、`visit_record`、`confirmation` 只能是 upload。
- 去重：公开文档 `sha256` 全局唯一；私有资料 `(org_id, sha256)` 唯一。同一份公开招股书被多个机构的项目使用时只存一份。
- `is_synthetic`：合成数据标记（spec 10.3），界面必须显示。
- `retention_until`：私有资料的到期日（上传时按 org_settings 计算）。
- `parse_status`：pending → parsing → parsed / partial / failed；partial/failed 可重新进入 parsing。

### project_documents
- 类型：关联表（project × document）　软删除：是
- `inquiry_round`：问询轮次（1–9），非问询文件为 NULL。唯一：`(project_id, document_id)`。
- 外键：project CASCADE；document RESTRICT（被项目引用的文档不能物理删除）。

### pages
- 类型：派生表　软删除：是　RLS：公开 + 本机构
- 用途：逐页文本和解析信息。story：US-03、US-04
- `text_source`：text_layer / ocr / none；`ocr_engine` 有值 ⇔ `text_source = 'ocr'`（CHECK）。
- `status`：ok / low_confidence / needs_manual（US-03 AC3、AC4）。
- `printed_page_no`：印刷页码（引用和底稿显示用），可能为空（封面、目录页）。
- 唯一：`(document_id, page_no)`。外键 document CASCADE。

### sections
- 类型：派生表　软删除：是　RLS：公开 + 本机构
- 用途：章节树（spec 11.3），抽取按 `kind` 路由。`kind` 取值见 SQL。
- `ordinal`：文档内先序遍历顺序，`(document_id, ordinal)` 唯一。`parent_id` 自引用 CASCADE。
- 索引 `sections_kind_idx` 服务于"取某文档某类章节"。

### doc_tables
- 类型：派生表　软删除：是　RLS：公开 + 本机构
- `cells`：二维数组 `[[cell, ...], ...]`，表头行数 `header_rows`；`markdown` 用于 BM25 和送模型。
- `structure_ok`：OCR 表格列数一致性校验结果（边界条件 20）。

### chunks
- 类型：派生表　软删除：是　RLS：公开 + 本机构
- 用途：**检索切片**（spec 11.4，约 500 tokens）。抽取切片不落库（运行时按模型预算现切）。
- `bm25_tokens`：jieba 分词后空格拼接；`tsv` 是其生成列，GIN 索引用于候选预筛，BM25 打分在应用层（`rank_bm25`，范围为单个项目的切片）。
- `embedding`：bge-m3 dense，1024 维；NULL 表示未向量化（model-server 降级时只走 BM25）。HNSW 索引（cosine）。
- 检索必须带 `document_id IN (该项目的文档)` 过滤。

### pipeline_tasks
- 类型：实体表　软删除：是
- 用途：Celery 任务的幂等和死信可见性（spec 17.4）。story：US-02 AC2、UC-1 E4
- `task_key`：模板见 contracts/tasks.yaml，未删除时唯一 → 投递前 `INSERT ... ON CONFLICT DO NOTHING`，冲突即说明已投递过。
- `result`：succeeded 时保存返回值，`begin()` 遇到已成功的同 key 直接返回它。`run_no`、`document_id`（按文档的步骤必填）、`error_code`（面向用户的错误分类）。
- 状态：queued → running → succeeded / failed；failed 且 attempts ≥ 上限 → dead；failed/dead → skipped（用户接受缺失）；运行取消时未完成的 → cancelled。dead 可由用户手动重试（软删除旧行并插入新行，attempts 归零）。

### extraction_runs
- 类型：实体表　软删除：是
- 用途：一次"某文档 × 某事实类型"的抽取运行，记录模型、prompt 版本、降级等级、Langfuse trace。
- 状态：running → succeeded / failed。
- 外键：document RESTRICT（有抽取记录的文档不能物理删）。

### facts
- 类型：派生表　软删除：是　RLS：公开 + 本机构
- 用途：抽取出的事实。story：US-04、US-07、US-10、US-26
- `kind`：见 SQL；`payload` 按 kind 的 JSON schema（`contracts/types/facts/*.json`，阶段 3 定义），repository 写入前校验。
- `subject_entity_id` / `object_entity_id`：实体消解后回填（消解前为 NULL）；实体删除时 SET NULL。
- `verify_status`：verified / verified_fuzzy / unverified；**只有前两种参与规则**。`similarity` 只在 fuzzy 时有值。
- `conflict`：map-reduce 合并时同 `merge_key` 取值不一致 → 两条都保留并都置 true（边界条件 17）。
- `page_end - page_start ≤ 1`（引用最多跨相邻两页，CHECK）。
- 索引：`facts_doc_kind_idx`（按文档和类型取事实）、`facts_merge_idx`（合并）、subject/object（按实体反查证据）。

### entity_candidates
- 类型：实体表　软删除：是　RLS：公开 + 本机构
- 用途：疑似同一人 / 同一公司（spec 12）。`entity_a_id < entity_b_id`（CHECK）保证同一对只存一次；`(a, b, kind)` 唯一。
- `org_id`：任一实体为私有时必须等于该机构，否则为 NULL。
- 候选本身不表示结论；复核结论在 reviews，确认后在 entity_links。

### entity_links
- 类型：实体表　软删除：是
- 用途：**机构私有**的确认结论（`SAME_PERSON` / `SAME_COMPANY`）。US-08 AC2
- 唯一：`(org_id, candidate_id)`；`review_id` → reviews RESTRICT（必须有复核记录）。
- 撤销确认：软删除本行并新增一条 reviews（decision = dismiss）。

### registry_facts
- 类型：派生表　软删除：是　RLS：公开 + 本机构
- `org_id`：查询对象是私有实体时等于该机构（触发器强制），否则 NULL。私有实体默认不查外部 provider（review S9）。
- 用途：工商数据链的结果（spec 10.2）。story：US-05
- `provider`：qcc_mcp / akshare / gleif / document / fixture；`fact_kind` 见 SQL；`raw_digest` 是原始响应的 SHA-256（不存原文中的个人证件信息）。
- 缓存命中：`valid_until > now()` 且 `is_deleted = 0` 的最新一条（索引 `registry_facts_lookup_idx`）。
- 不做唯一约束（保留历史），并发重复查询由 Redis 锁 `registry:<entity_id>:<provider>` 防止。

### provider_calls
- 类型：只插入表　RLS：否
- 用途：外部调用计量（企查查额度报表、DeepSeek 成本、交易所请求）。US-05 AC3、US-20。实时额度在 Redis，本表用于历史和报表。

### graph_edges
- 类型：派生表　软删除：是　RLS：公开 + 本机构
- 用途：Neo4j 边的 PG 快照（降级 L3 时 graph 服务用递归 CTE 在本表上做 ≤ 2 跳查询）。graph 服务写 Neo4j 时同一事务性步骤内写本表（先 PG 后 Neo4j；Neo4j 失败则任务重试，PG 写入幂等）。
- `edge_key`：`sha256(org_id 或 'public' | src | dst | rel_type | discriminator)`，discriminator 例如 CUSTOMER_OF 的年度；未删除时唯一 → upsert。
- `strength`：strong / weak（spec 13）。`fact_ids`：支撑这条边的事实；`provider`：document / qcc_mcp / akshare / gleif / fixture / review（review = 复核确认产生的 SAME_PERSON 等私有边）。
- 索引：src、dst（递归查询两个方向）。

### rule_sets
- 类型：字典/配置表　软删除：是　写入者：`nexus_common.bootstrap.load_rulesets`（从 `contracts/rulesets/*.yaml` 加载）；应用只读
- `code` + `version`（semver）唯一；每个 code 至多一个 `is_active`（部分唯一索引）。`definition` 存 YAML 原文，`sha256` 记入底稿 manifest。

### rule_runs
- 类型：实体表　软删除：是
- 用途：一次规则集运行；`graph_backend`：neo4j / pg_snapshot（降级时为后者）。状态 running → succeeded / failed。
- `coverage`：每条规则的覆盖率（targets、targets_with_data、hits、data_insufficient、layers），见 services/rules/README.md。

### flags
- 类型：实体表　软删除：是
- 用途：红旗。story：US-07、US-08、US-16、US-17、US-18、US-25
- `rule_id`：如 `CN-01`、`PV-05`、`HK-03`、`HKC-01`、`KYB-02`（CHECK 格式）。
- `outcome`：hit（命中）/ data_insufficient（规则需要的数据缺失，spec 14 的 `requires`）。
- `path` / `evidence`：结构在 contracts/types 定义；evidence 元素为 `{fact_id}` 或 `{txn_id}`（流水规则）加文档、页码、引用。
- `dedupe_key`：`<rule_id>:<subject>:<object>`；`(project_id, dedupe_key)` 未删除时唯一 → 重跑规则时 upsert（US-07 AC2）。重跑后已不再命中的旧红旗：若 review_status = open 则软删除；若已复核则保留并在界面标注"本次运行未再命中"。
- `review_status`：open → confirmed / dismissed（hit），open → confirmed（data_insufficient 被 acknowledge 时记为 confirmed）；只能通过写 reviews 改变（同一事务）。
- `missing_requirements`：data_insufficient 时缺失的数据类型。data_insufficient 的 severity 固定 info。

### reviews
- 类型：只插入表
- 用途：所有复核意见（红旗、疑似同一人、底稿导出批准）。US-08 AC1：不可删除，只能追加。
- `target_type` + `target_id`：多态引用（不建 FK），由服务层校验目标存在且属于同一项目。
- `decision`：confirm / dismiss / comment / acknowledge / approve_export / complete_review；`reason` 必填；dismiss 必须带 `dismiss_category`（CHECK）。`target_type` 增加 project（复核完成的签字记录）。
- 外键：reviewer_id → users RESTRICT；project RESTRICT（有复核记录的项目不能物理删除）。

### dd_templates
- 类型：实体表　软删除：是　RLS：公开 + 本机构
- 用途：底稿模板（spec 15）。内置模板 `org_id IS NULL`，`(code, version)` 唯一；机构模板 `(org_id, code, version)` 唯一。新版本 = 新行，旧版本保留（导出记录引用的版本不能变）。
- `validation`：上传时的占位符校验结果 `{ok, errors:[{placeholder, message}]}`（US-11 AC1）。

### exports
- 类型：实体表　软删除：是
- 用途：底稿包。story：US-10
- 状态：pending → building → awaiting_approval → approved；building → failed；failed 可重新进入 building。awaiting_approval / approved 必须有 `object_key` 和 `manifest_sha256`（CHECK）。
- 批准 = 写一条 reviews（decision = approve_export，target = export）+ 条件更新本行状态（同一事务）。

### qa_sessions / qa_messages
- qa_sessions：实体表，软删除；一个用户在一个项目（可选绑定某红旗）的问答会话。
- qa_messages：只插入表；`rewritten_query`、`linked_entities`、`citations`、`dropped_sentences`（因引用校验失败删掉的句子数）。US-12
- 短期记忆在 Redis（TTL 24h），本表是持久记录。

### bank_statement_mappings
- 类型：字典表　软删除：是　RLS：公开 + 本机构
- 用途：银行流水列映射模板。内置 `org_id IS NULL`；机构可新增自己的。`mapping` 结构在 contracts/types 定义（表头行、列名映射、借贷分列或单列带符号、日期格式列表）。

### bank_accounts
- 类型：实体表　软删除：是
- `account_no_enc`：**应用层** AES-256-GCM 加密（密钥来自环境变量 `NEXUS_DATA_KEY`，不进数据库、不出现在 SQL 里）；`account_no_hash`：HMAC-SHA256（同一密钥派生的 HMAC 子密钥），用于去重和配对；`account_last4` 用于显示。
- 唯一：`(project_id, account_no_hash)`。
- 说明：spec v1.1 写的是 pgcrypto 加密，这里改为应用层加密，理由是 pgcrypto 需要把密钥放进 SQL 语句，会出现在日志和 `pg_stat_statements` 里（spec 同步更新）。

### bank_imports
- 类型：实体表　软删除：是
- 状态：proposed（已解析，等待确认映射）→ confirmed（用户确认，`confirmed_by`、`account_id` 必填）→ imported；任何状态 → failed。US-24 AC2：未知格式必须经过 proposed → confirmed，不能跳过。
- 唯一：每个 document 至多一个未删除的导入。重新导入 = 软删除旧导入及其交易，新建导入。

### bank_transactions
- 类型：派生表　软删除：是
- `amount` 恒为正，方向在 `direction`（in / out）；`balance` 可空（部分银行不提供）。
- `balance_ok`：余额连续性校验结果（US-24 AC3）；不连续的行照常导入并标记。
- `counterparty_entity_id`：实体消解后回填；`counterparty_acct_hash` 用于和其他账户配对。
- `paired_txn_id`：内部转账配对（边界条件 19），配对的交易不重复计入规则统计。
- 唯一：`(import_id, source_row)`。索引：`(project_id, txn_at)`（PV-01、PV-05 时间窗口查询）、对手方实体、对手方账号 hash。

### audit_logs
- 类型：只插入表　RLS：否
- 用途：US-22、US-14 AC2（越权访问 result = denied）。`trace_id` 与 Langfuse / loguru 一致。
- 读取：只通过 gateway 的审计接口，按 `org_id` 显式过滤；platform_admin 只能看 `org_id IS NULL` 的平台事件。

### eval_runs / eval_cases
- eval_runs：实体表；`suite` 为 E1–E10；`dataset_version` 对应仓库 `eval/datasets/` 下的版本目录。
- eval_cases：只插入表；每个用例的期望、实际、是否通过。US-19
- ground truth 数据集本身以文件形式版本化在仓库中，不存数据库。

## Neo4j 模型

| 项 | 定义 |
|---|---|
| 节点标签 | `Company`、`Person`、`Trust`、`Fund`；发行人额外加 `Issuer` |
| 节点属性 | `id`（= entities.id）、`name`、`uscc`、`org_id`（公开为 `'public'`） |
| 约束 | 每个标签 `id` 唯一：`CREATE CONSTRAINT company_id IF NOT EXISTS FOR (n:Company) REQUIRE n.id IS UNIQUE`（四个标签各一条）；`Company.uscc` 唯一（允许为空） |
| 索引 | `Company.name`、`Person.name`、各标签 `org_id` |
| 关系 | 类型同 graph_edges.rel_type；属性 `edge_key`（唯一，关系属性唯一约束 `REQUIRE r.edge_key IS UNIQUE`）、`strength`、`fact_ids`、`provider`、`as_of`、`org_id`，以及类型特有属性（HOLDS.ratio、CUSTOMER_OF.year/amount/share …） |
| 机构过滤 | 所有查询必须带 `WHERE n.org_id IN ['public', $org] AND r.org_id IN ['public', $org]`（路径上每个节点和关系），由 graph 服务的查询构造器统一追加 |
| 写入 | `MERGE` 按 `id` / `edge_key`，幂等 |
| 初始化 | graph 服务启动时执行 `services/graph/neo4j/constraints.cypher`（幂等） |

## 并发与一致性

| 场景 | 方案 |
|---|---|
| 同一机构重复新建同一发行人项目 | 部分唯一索引 `projects_issuer_uq` 兜底；捕获唯一冲突返回 409 并附已有项目 id |
| 同一项目被重复触发核查（边界条件 13） | Redis 锁 `project:<id>:pipeline`（SET NX PX，带续期）+ 状态条件更新：`UPDATE projects SET status='ingesting' WHERE id=$1 AND status IN ('created','partial','done') RETURNING id`，0 行 → 409 |
| 状态推进 | 一律条件更新 `UPDATE ... SET status=$to WHERE id=$id AND status=$from`，0 行说明状态已被别人推进，任务放弃并记录；同一事务写 project_status_history |
| Celery 任务重复投递 / 重试 | `pipeline_tasks.task_key` 唯一 + `INSERT ... ON CONFLICT DO NOTHING`；各步骤写入用 upsert（facts 按 merge_key、graph_edges 按 edge_key、flags 按 dedupe_key） |
| 复核红旗 | 一个事务内：`SELECT ... FROM flags WHERE id=$1 FOR UPDATE` → 插入 reviews → 更新 `flags.review_status`；并发复核按到达顺序串行，最后一条生效且全部留痕 |
| 确认疑似同一人 | 同一事务：插入 reviews → 插入 entity_links（唯一约束防重复确认）→ 插入 graph_edges（provider = review）；提交后投递"重跑受影响规则"任务 |
| 底稿导出前提（US-10 AC4） | 事务内 `SELECT ... FROM projects WHERE id=$1 FOR UPDATE`，检查不存在 `review_status='open' AND outcome='hit'` 的红旗，再插入 exports；检查和插入在同一锁内 |
| 底稿批准 | 条件更新 `UPDATE exports SET status='approved' WHERE id=$1 AND status='awaiting_approval'` + 插入 reviews，同一事务 |
| 工商查询重复调用 | Redis 锁 `registry:<entity_id>:<provider>`；拿锁后先查缓存再调用 |
| 企查查额度 | Redis `INCR quota:qcc:<yyyymmdd>`（带过期），超过上限立即放弃并标注 L2；每分钟次数用令牌桶 |
| 实体创建竞争（两个 worker 同时创建同一 uscc 公司） | 部分唯一索引 + `INSERT ... ON CONFLICT (COALESCE(org_id, '00000000-0000-0000-0000-000000000000'::uuid), uscc) WHERE uscc IS NOT NULL AND is_deleted = 0 DO UPDATE SET updated_at = now() RETURNING id`（冲突目标必须与 entities_uscc_uq 的表达式完全一致） |
| 银行流水导入 | 同一 document 唯一导入（部分唯一索引）；导入在单事务内批量插入（COPY 到临时表再 INSERT SELECT），失败整体回滚，状态置 failed |
| 规则集激活 | 部分唯一索引保证每个 code 只有一个 active 版本；切换在单事务内先取消旧版本再激活新版本 |

## story 覆盖表

| story | 读 | 写 |
|---|---|---|
| US-01 新建项目 | projects、project_groups、project_group_members | projects、project_members、project_status_history、pipeline_tasks |
| US-02 采集 | projects | documents、project_documents、pipeline_tasks、provider_calls |
| US-03 解析 | documents | pages、sections、doc_tables、chunks、documents.parse_status |
| US-04 抽取校验 | pages、sections、doc_tables | extraction_runs、facts、entities、entity_aliases、entity_candidates |
| US-05 工商补全 | entities、registry_facts、org_settings | registry_facts、provider_calls、entities.attrs |
| US-06 图谱查看 | graph_edges / Neo4j、facts、pages | — |
| US-07 红旗 | rule_sets、graph_edges / Neo4j、facts、bank_transactions | rule_runs、flags |
| US-08 复核 | flags、entity_candidates、project_members | reviews、flags、entity_links、graph_edges |
| US-09 跨公司穿透 | entities、entity_aliases、graph_edges / Neo4j、projects | — |
| US-10 底稿包 | flags、reviews、facts、registry_facts、dd_templates | exports、reviews |
| US-11 自定义模板 | dd_templates | dd_templates、audit_logs |
| US-12 案件内问答 | chunks、facts、entities、entity_aliases | qa_sessions、qa_messages |
| US-13 SSO | orgs、users | users |
| US-14 隔离墙 | project_group_members、project_members、projects | audit_logs |
| US-15 降级与阈值 | org_settings（Nacos 另存） | org_settings、audit_logs |
| US-16 港股 14A | facts、graph_edges / Neo4j | rule_runs、flags |
| US-17 基石独立性 | facts、graph_edges / Neo4j、registry_facts | rule_runs、flags |
| US-18 KYB | registry_facts、graph_edges / Neo4j | projects、rule_runs、flags |
| US-19 评测面板 | eval_runs、eval_cases | eval_runs、eval_cases |
| US-20 健康看板 | （Prometheus）provider_calls | — |
| US-21 限流 | （Redis） | audit_logs |
| US-22 操作留痕 | audit_logs、project_status_history | audit_logs |
| US-23 上传私有资料 | org_settings、project_members | documents、project_documents、audit_logs |
| US-24 流水标准化 | documents、bank_statement_mappings | bank_imports、bank_accounts、bank_transactions |
| US-25 流水核查 | bank_transactions、entities、graph_edges | rule_runs、flags |
| US-26 合同和走访 | pages、sections | extraction_runs、facts、entities |

## 有意不做的

- 不在数据库存角色：角色以 Keycloak token 为准，避免两处不一致。
- 不存抽取切片：运行时按模型预算现切，切法变了不需要迁移。
- 不建 MongoDB、Milvus（spec D6、D7）。
- `registry_facts` 不加唯一约束：要保留查询历史，用"取最新有效一条"读取。
- `reviews.target_id` 不建外键：多态引用，由服务层校验。
- LangGraph checkpoint 表由 bootstrap 以 owner 身份调用 `setup()` 在 schema `langgraph` 中创建（schema 和默认授权在 0001 中）。
- 不做分区表：v1 数据量（约 100 个项目、百万级页面行以内）不需要。
- 不写 0002 种子迁移：内置底稿模板和银行映射模板需要 MinIO 对象，由阶段 3 的初始化脚本（`make seed`）写入；规则集由 rules 服务启动时从 YAML 加载。
