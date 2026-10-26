# 数据模型（M2–M4 增量）

> 对应 `db/migrations/0002_m2m4.up.sql` / `.down.sql`（在 `pgvector/pgvector:pg16` 上跑 up → down → up，
> 由 `packages/nexus-common/tests/integration/test_planner_migrations.py` 校验）。
> 0001 的表结构与语义见 `planning/data-model.md`，**本文件只写增量**；两者冲突时以迁移 SQL 为准。
> ORM 由 T31 写在 `nexus_common.models`，必须与这里逐字一致。

## 约定（沿用 0001，只有新增的补充）

| 项 | 约定 |
|---|---|
| 机构隔离 | 新表分三类：**严格机构表**（`org_id = app_org_id()`，FORCE RLS）、**机构 + 平台表**（`org_id IS NOT DISTINCT FROM app_org_id()`，`NULL` = 平台行）、**无 RLS 的平台字典表**（与 `rule_sets` 同类） |
| 新增审计列 | 与 0001 相同：`created_by`/`updated_by`/`created_at`/`updated_at`/`is_deleted`；`updated_at` 由 `set_updated_at()` 触发器维护 |
| 只插入表 | `degrade_events`、`config_changes` 只有 `created_by`/`created_at`，由 `forbid_mutation()` 禁止 UPDATE/DELETE |
| 派生行机构一致 | `ocr_runs.org_id` 必须等于 `documents.org_id`（触发器 `ocr_runs_doc_org` → `enforce_doc_org()`） |
| 金额/比例 | `numeric` 列 + JSON 里的十进制字符串；不用 float |
| 授权 | 新表全部显式 `GRANT`（0001 的动态授权只覆盖 0001 当时的表）：只读表 `SELECT`，只插入表 `SELECT, INSERT`，其余 `SELECT, INSERT, UPDATE, DELETE` |

## 新表

### org_sso_configs（M2，严格机构表）
- 用途：机构在 Keycloak 里的客户端配置（多机构时 `client_id`、`realm`、`redirect_uris` 各机构不同）。US-13。
- 主键就是 `org_id`（一机构一行，随机构删除级联）。
- `issuer` / `jwks_uri` 由部署决定，机构管理员只能改 `redirect_uris` 与 `enabled`。
- 读取：gateway 在 OIDC 模式下按 `org_code` → `orgs` → 本表拿 `client_id`/`realm`（Redis 缓存 60s）。

### model_versions（M3/M4，无 RLS）
- 用途：模型注册表。`kind`：`base_chat`（本机 vLLM 的 Qwen3-1.7B 底座）、`lora_adapter`（微调产物）、
  `embedding`（bge-m3）、`reranker`（bge-reranker-v2-m3）。
- `code` 未删除时唯一；`(provider, model_name)` 唯一（防止同一 LiteLLM 模型名出现两次）。
- `context_budget_tokens`：该模型允许的**输入**切片预算（spec 11.3 的 12k / 3k 落在这里）。
- `status`：`available` / `unavailable`（本机进程没起来）/ `disabled`（人工关掉）。
- `metrics`：评测数字（E3/E4），键见 `eval/harness/README.md`。
- `CHECK`：`kind = 'lora_adapter'` 时必须有 `base_model_code` 与 `adapter_object_key`（避免挂一个没有权重的 adapter）。

### model_routes（M3/M4，无 RLS）
- 用途：`purpose × data_class → 主模型 / 降级模型`。`purpose` ∈ extract / qa / draft / map_columns；
  `data_class` ∈ public / private。
- `(purpose, data_class)` 未删除时唯一：每个组合只有一条生效路由。
- **`data_class = 'private'` 的 primary 必须是 `provider = 'vllm'`**（应用层校验，不写成 CHECK，
  因为将来可能接别本机推理后端）：这是 spec US-23 AC3 的数据侧保障。
- 为空时 `nexus_common.llm` 回退到 `llm/routes.yaml` 的静态默认值。

### degrade_events（M3，机构 + 平台表，只插入）
- 用途：每次降级/熔断/故障注入的留痕，写 `nexus_degrade_events_total` 指标；`GET /system/degrade` 的事件时间线。
- `org_id` 为 NULL 表示平台事件（例如 Nacos 不可用）。
- 索引：`(org_id, created_at DESC)`、`(project_id, created_at DESC)`。

### fault_injections（M3，机构 + 平台表）
- 用途：E7 故障注入。`component` 与熔断器名一致（deepseek/vllm/neo4j/model_server/mineru/qcc_mcp/
  akshare/gleif/四个交易所）；`mode` ∈ off / timeout / error / circuit_open / slow。
- `active_until` 过期即失效（不需要清理任务）；`params` 存 `{slow_ms, error_rate, status_code}`。
- `org_id` 为 NULL = 全局注入（影响所有机构，只有 platform_admin 能建）。

### config_changes（M3，机构 + 平台表，只插入）
- 用途：Nacos 与机构设置变更的留痕（US-15 AC1 要求记录操作人和时间）。`source` ∈ nacos / api / bootstrap。
- `key` 是配置键（`degrade.level`、`llm.route.extract`、`rule.thresholds.cn_ipo`…），`old_value`/`new_value` 是 jsonb。

### provider_quota_days（M2，机构 + 平台表）
- 用途：按天持久化付费/限额 provider 的用量（Redis 是实时值，这里是报表与告警依据，US-20 额度 < 20% 告警）。
- 唯一键 `(provider, day, COALESCE(org_id, 零 uuid))`；`org_id` 为 NULL = 平台共享额度（企查查默认共享）。
- `used` 只增不减；`quota` 来自当天的 Nacos 配置（变更后当天的记录不回溯修改）。

### export_items（M2，严格机构表）
- 用途：底稿包里的**每个目录项一行**。US-10 AC1 / SC-7 要求 5-12 节全部条目都存在。
- `status`：`generated`（有 `object_key` + `sha256`）/ `manual_required`（有 `reason`）/
  `not_applicable`（有 `reason`）/ `failed`（有 `reason`）。
- `CHECK`：`generated` ⇔ `object_key` 与 `sha256` 非空；非 `generated` 必须有 `reason`。
- `(export_id, code)` 未删除时唯一；`code` 是中证协目录编号（`5-12-14-2` 这种），`sort_order` 决定展示顺序。
- manifest.json 的 `files[]` 与 `status = 'generated'` 的行一一对应（T56 的 `verify_manifest` 校验）。

### upload_batches（M3，严格机构表）
- 用途：一次私有资料上传（可含 ≤ 20 个文件）。US-23 AC1。
- `status`：open → processing → imported / failed。
- 文件本体只在 `documents` + MinIO `private-<org_id>`；本表只记批次与计数。
- `documents.upload_batch_id` 指向本表（`ON DELETE SET NULL`，删批次不删文件）。

### ocr_runs（M3，严格机构表 + 派生行）
- 用途：每页每次 OCR 尝试一行（MinerU OCR → Docling + EasyOCR）。供 E10 与排障用；`pages` 上保存**最终**结果。
- `engine` ∈ mineru / docling / easyocr；`status` ∈ ok / failed / skipped。
- `CHECK`：`status = 'ok'` 时 `confidence` 非空（平均置信度，0–1）。
- `table_structure_ok`：OCR 表格列数一致性（边界条件 20）；false 时该页也标 `low_confidence`。
- 唯一 `(document_id, page_no, engine)` 未删除时唯一（重解析时软删除旧行再插）。
- 触发器：`org_id` 必须等于 `documents.org_id`。

### ubo_results（M4，严格机构表）
- 用途：一次受益所有人计算的最终清单（KYB-01～03 的输出），供 `kyb_ubo` 底稿与 `GET /kyb/projects/{id}/ubo`。
- `entity_id`：被穿透的企业；`person_entity_id`：受益自然人（兜底高管时允许为空）。
- `ratio`：同一自然人所有路径求和后的 0–1 比例（`numeric(9,6)`）。
- `control_type`：equity_25 / voting_proxy / concert_action / agreement_control / senior_management_fallback。
- `path`：`[{edge_key, rel_type, ratio}]`；`incomplete` + `missing_note`：股权链中断（UC-3 异常）——
  已算出的部分照常输出，结论标注"不完整"。
- 唯一 `(project_id, entity_id, COALESCE(person_entity_id, 零 uuid), control_type)` 未删除时唯一 → 重算 upsert。
- `CHECK`：`person_entity_id IS NOT NULL OR control_type = 'senior_management_fallback'`。

### eval_datasets（M4，无 RLS）
- 用途：数据集版本登记（`suite` E1–E10、`version`、仓库内路径、case 数、sha256）。`(suite, version)` 唯一。
- 数据集本体在 `eval/datasets/<suite>/<version>/`，不进数据库。

### finetune_runs（M4，无 RLS）
- 用途：LoRA 训练记录（`code` 与 `model_versions.code` 对应、`base_model`、`dataset_version`、
  adapter 对象键、超参、指标、状态）。`code` 未删除时唯一。
- 训练是用户手动跑的（`finetune/train_lora.py`），本表由脚本写，服务只读。

## 被修改的表与列

| 表 | 变更 | 原因 |
|---|---|---|
| `users` | +`is_active boolean`、+`last_login_at timestamptz` | 停用用户（SSO 侧删除前的镜像）、显示最近登录（US-13） |
| `projects` | +`template_id → dd_templates` | 项目选定的底稿模板（`ON DELETE SET NULL`，模板停用不影响历史导出） |
| `documents` | +`upload_batch_id`、+`source_note`、+`physical_deleted_at` | 私有资料批次、来源说明（US-23 AC1）、保留期到期物理删除时间 |
| `pages` | +`ocr_chain jsonb`（默认 `[]`） | 逐页 OCR 尝试链（`[{engine,status,confidence,duration_ms}]`），最终结果仍在 `ocr_engine/ocr_confidence/status` |
| `facts` | `kind` 的 CHECK +4 值：`confirmation`、`connected_transaction`、`control_arrangement`、`underwriter` | 函证（3-8-2、2-2-12-6）、港股关连交易披露（HK-05）、KYB 实际控制（KYB-02）、承销团（HKC-01） |
| `dd_templates` | +`source_filename`、+`placeholders text[]`、+`status (draft/validated/disabled)` | 机构模板上传与占位符校验结果（US-11 AC1） |
| `exports` | +`template_version`、+`item_counts`、+`approved_by`、+`approved_at` | 目录项统计（`{generated, manual_required, not_applicable, failed}`）、批准人与时间（P4） |
| `bank_imports` | +`confirmed_at` | 用户确认列映射的时间（US-24 AC2） |
| `bank_transactions` | +`raw jsonb` | 原始行（脱敏后）用于排障与重新映射，不参与规则 |
| `eval_runs` | +`model_version_id`、+`dataset_id`、+`notes` | E4 模型对比、数据集版本追溯 |
| `extraction_runs` | +`model_version_id` | 记录本次抽取用的具体模型（底座/LoRA adapter） |

## 与 0001 的交互（不许改 0001）

- `facts.kind` 的 CHECK 名字是 PostgreSQL 自动生成的 `facts_kind_check`；0002 先 `DROP CONSTRAINT IF EXISTS`
  再 `ADD CONSTRAINT facts_kind_check`，down 里反向还原成 0001 的 14 个值。**不要**改成别的约束名。
- 0001 的动态 `GRANT` 只覆盖当时的表，所以 0002 对新表逐类授权（见迁移末尾）。
- 0001 的 `enforce_doc_org()` / `enforce_entity_org()` / `set_updated_at()` / `forbid_mutation()` 直接复用，
  不新建同名函数。
- `rule_sets.code` 的 CHECK 只允许五个规则集代码，**0002 不动它**（新增规则集是本文件之外的仓库文件）。

## 有意不做

- 不给 `model_versions` / `model_routes` 加 `org_id`：本机只有一个模型进程，机构差异靠 `org_settings` 与
  `model_routes.data_class` 表达；未来要多机构独立模型时再加列（新增迁移）。
- 不存 UBO 的原始图：`ubo_results.path` 只存边键与比例，图本身在 Neo4j / `graph_edges`。
- 不建 `export_files` 表：包内文件清单在 `exports.manifest`（jsonb）与 `export_items`（目录项）两处，
  文件级 SHA-256 在 manifest 里；单独建表只会两边不一致。
- 不做分区、不加唯一约束到 `registry_facts`（沿用 0001 的"取最新有效一条"）。
- `degrade_events` 不做按月归档：v1 数据量（百万行以内）不需要。
