-- Cyron Nexus 0002_m2m4 —— M2–M4 的新表与新列（Keycloak SSO / 底稿包 / 私有资料 / 流水 / 合同走访 /
-- 评测 / 问答 / KYB / 模型版本 / 降级与观测）。
--
-- 规则沿用 0001_init（planning/data-model.md#约定、planning/data-model-m2m4.md）：
--   * 每张实体表 5 个审计列，updated_at 由触发器 set_updated_at() 维护；流水表只有 created_by/created_at
--     并由 forbid_mutation() 禁止 UPDATE/DELETE。
--   * 所有业务唯一约束都是 WHERE is_deleted = 0 的部分唯一索引。
--   * 机构表 FORCE ROW LEVEL SECURITY；公开+本机构表读写策略不同；计量/事件表用 IS NOT DISTINCT FROM。
--   * 派生行（ocr_runs）的 org_id 必须等于父文档的 org_id，由 enforce_doc_org() 兜底。
-- 不改 0001 的任何对象；0002_m2m4.down.sql 完整回滚。

-- ---------------------------------------------------------------- SSO（M2）
-- 每个机构在 Keycloak 里的客户端配置。机构管理员可以改 redirect_uris / 开关，不能改 issuer（部署级）。
CREATE TABLE org_sso_configs (
  org_id        uuid PRIMARY KEY REFERENCES orgs(id) ON DELETE CASCADE,
  issuer        text NOT NULL CHECK (length(issuer) BETWEEN 1 AND 500),
  client_id     text NOT NULL CHECK (length(client_id) BETWEEN 1 AND 200),
  realm         text NOT NULL CHECK (length(realm) BETWEEN 1 AND 100),
  jwks_uri      text NOT NULL DEFAULT '',
  redirect_uris text[] NOT NULL DEFAULT '{}',
  enabled       boolean NOT NULL DEFAULT true,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);

ALTER TABLE users
  ADD COLUMN is_active    boolean NOT NULL DEFAULT true,
  ADD COLUMN last_login_at timestamptz;

-- ---------------------------------------------------------------- 模型版本与路由（M3 本地底座 / M4 LoRA）
-- 平台级字典，应用只读（与 rule_sets 同类），不启用 RLS。
CREATE TABLE model_versions (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code                  text NOT NULL CHECK (code ~ '^[a-z0-9][a-z0-9._-]{1,60}$'),  -- 如 qwen3-1.7b-4bit-lora-e3
  kind                  text NOT NULL CHECK (kind IN ('base_chat','lora_adapter','embedding','reranker')),
  provider              text NOT NULL CHECK (provider IN ('vllm','deepseek','model_server')),
  model_name            text NOT NULL,            -- LiteLLM 的 model 名或本机服务上的名字
  base_model_code       text,                     -- kind = lora_adapter 时指向底座
  adapter_object_key    text,                     -- LoRA adapter 在 MinIO 的对象键
  quantization          text,                     -- 如 4bit / fp16
  context_budget_tokens integer NOT NULL DEFAULT 12000 CHECK (context_budget_tokens BETWEEN 512 AND 200000),
  status                text NOT NULL DEFAULT 'available' CHECK (status IN ('available','unavailable','disabled')),
  metrics               jsonb NOT NULL DEFAULT '{}'::jsonb,   -- 评测数字（F1、成本、延迟，见 E3/E4）
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (kind <> 'lora_adapter' OR (base_model_code IS NOT NULL AND adapter_object_key IS NOT NULL))
);
CREATE UNIQUE INDEX model_versions_code_uq ON model_versions (code) WHERE is_deleted = 0;
CREATE UNIQUE INDEX model_versions_name_uq ON model_versions (provider, model_name) WHERE is_deleted = 0;

CREATE TABLE model_routes (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  purpose           text NOT NULL CHECK (purpose IN ('extract','qa','draft','map_columns')),
  data_class        text NOT NULL CHECK (data_class IN ('public','private')),
  primary_model_id  uuid NOT NULL REFERENCES model_versions(id) ON DELETE RESTRICT,
  fallback_model_id uuid REFERENCES model_versions(id) ON DELETE RESTRICT,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (fallback_model_id IS NULL OR fallback_model_id <> primary_model_id)
);
CREATE UNIQUE INDEX model_routes_uq ON model_routes (purpose, data_class) WHERE is_deleted = 0;

-- ---------------------------------------------------------------- 降级、故障注入、配置变更（M3）
-- 降级事件：只插入；每条红旗/底稿的 degraded_level 在这里留痕，Prometheus 计数也来自这里。
CREATE TABLE degrade_events (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid REFERENCES orgs(id) ON DELETE RESTRICT,      -- NULL = 平台事件
  project_id  uuid REFERENCES projects(id) ON DELETE CASCADE,
  level       smallint NOT NULL CHECK (level BETWEEN 1 AND 4),
  component   text NOT NULL,          -- 熔断器名：deepseek、vllm、neo4j、model_server、mineru、qcc_mcp……
  reason      text NOT NULL,
  trigger     text NOT NULL CHECK (trigger IN ('auto','manual','fault_injection')),
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX degrade_events_org_idx ON degrade_events (org_id, created_at DESC);
CREATE INDEX degrade_events_project_idx ON degrade_events (project_id, created_at DESC);

-- 故障注入（E7）：按组件临时关闭/超时/报错。active_until 过期即失效，不需要清理任务。
CREATE TABLE fault_injections (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id       uuid REFERENCES orgs(id) ON DELETE CASCADE,       -- NULL = 全局
  component    text NOT NULL CHECK (component IN
               ('deepseek','vllm','neo4j','model_server','mineru','qcc_mcp','akshare','gleif','sse','szse','bse','hkex')),
  mode         text NOT NULL CHECK (mode IN ('off','timeout','error','circuit_open','slow')),
  params       jsonb NOT NULL DEFAULT '{}'::jsonb,              -- {slow_ms, error_rate, status_code}
  active_until timestamptz NOT NULL,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE INDEX fault_injections_component_idx ON fault_injections (component, active_until);

-- Nacos / 机构设置变更留痕（US-15 AC1、US-22）：只插入。
CREATE TABLE config_changes (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id     uuid REFERENCES orgs(id) ON DELETE RESTRICT,        -- NULL = 平台级配置
  key        text NOT NULL,                                      -- 如 degrade.level、llm.route.extract
  old_value  jsonb NOT NULL DEFAULT 'null'::jsonb,
  new_value  jsonb NOT NULL DEFAULT 'null'::jsonb,
  source     text NOT NULL CHECK (source IN ('nacos','api','bootstrap')),
  actor      text NOT NULL,
  created_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX config_changes_key_idx ON config_changes (key, created_at DESC);

-- 企查查/AKShare/GLEIF 的按日额度（Redis 是实时值，这里是报表和告警的持久值）。
CREATE TABLE provider_quota_days (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id     uuid REFERENCES orgs(id) ON DELETE CASCADE,         -- NULL = 平台共享额度
  provider   text NOT NULL CHECK (provider IN ('qcc_mcp','akshare','gleif')),
  day        date NOT NULL,
  used       integer NOT NULL DEFAULT 0 CHECK (used >= 0),
  quota      integer NOT NULL CHECK (quota >= 0),
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX provider_quota_days_uq
  ON provider_quota_days (provider, day, COALESCE(org_id, '00000000-0000-0000-0000-000000000000'::uuid))
  WHERE is_deleted = 0;

-- ---------------------------------------------------------------- 底稿包（M2）
ALTER TABLE dd_templates
  ADD COLUMN source_filename text,
  ADD COLUMN placeholders    text[] NOT NULL DEFAULT '{}',
  ADD COLUMN status          text NOT NULL DEFAULT 'validated'
                             CHECK (status IN ('draft','validated','disabled'));

ALTER TABLE projects
  ADD COLUMN template_id uuid REFERENCES dd_templates(id) ON DELETE SET NULL;

ALTER TABLE exports
  ADD COLUMN template_version integer,
  ADD COLUMN item_counts      jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {generated, manual_required, not_applicable, failed}
  ADD COLUMN approved_by      uuid REFERENCES users(id) ON DELETE SET NULL,
  ADD COLUMN approved_at      timestamptz;

-- 底稿包里每个目录项一行：5-12 节全部条目都必须存在（有内容 / 需人工补充 / 不适用 + 原因），
-- manifest.json 的 files[] 与这里的 generated 行一一对应（spec US-10 AC1）。
CREATE TABLE export_items (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  export_id   uuid NOT NULL REFERENCES exports(id) ON DELETE CASCADE,
  code        text NOT NULL CHECK (length(code) BETWEEN 1 AND 40),   -- 中证协目录编号，如 5-12-14-2
  title       text NOT NULL,
  status      text NOT NULL CHECK (status IN ('generated','manual_required','not_applicable','failed')),
  reason      text,                                                  -- 不适用/需人工补充的原因
  object_key  text,                                                  -- 包内相对路径
  sha256      char(64) CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  sort_order  integer NOT NULL DEFAULT 0,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (status = 'generated' OR reason IS NOT NULL),
  CHECK (status <> 'generated' OR (object_key IS NOT NULL AND sha256 IS NOT NULL))
);
CREATE UNIQUE INDEX export_items_uq ON export_items (export_id, code) WHERE is_deleted = 0;
CREATE INDEX export_items_org_idx ON export_items (org_id, export_id);

-- ---------------------------------------------------------------- 私有资料（M3）
-- 一次上传（一个批次可含多个文件）；文件本体仍只在 documents + MinIO。
CREATE TABLE upload_batches (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id  uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  note        text,
  status      text NOT NULL DEFAULT 'open' CHECK (status IN ('open','processing','imported','failed')),
  file_count  integer NOT NULL DEFAULT 0 CHECK (file_count >= 0),
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE INDEX upload_batches_project_idx ON upload_batches (project_id, created_at DESC) WHERE is_deleted = 0;

ALTER TABLE documents
  ADD COLUMN upload_batch_id     uuid REFERENCES upload_batches(id) ON DELETE SET NULL,
  ADD COLUMN source_note         text,            -- 上传时的来源说明（US-23 AC1）
  ADD COLUMN physical_deleted_at timestamptz;     -- 保留期到期物理删除的时间（删除动作另写 audit_logs）

-- 扫描页 OCR 链：每次尝试一行（MinerU OCR → Docling + EasyOCR）。pages 上保存最终结果。
CREATE TABLE ocr_runs (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- 必须等于 documents.org_id（触发器）
  document_id uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  page_no     integer NOT NULL CHECK (page_no >= 1),
  engine      text NOT NULL CHECK (engine IN ('mineru','docling','easyocr')),
  status      text NOT NULL CHECK (status IN ('ok','failed','skipped')),
  confidence  numeric(4,3) CHECK (confidence BETWEEN 0 AND 1),
  duration_ms integer CHECK (duration_ms >= 0),
  table_structure_ok boolean,          -- 表格列数一致性校验（边界条件 20）
  error       text,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (status <> 'ok' OR confidence IS NOT NULL)
);
CREATE UNIQUE INDEX ocr_runs_uq ON ocr_runs (document_id, page_no, engine) WHERE is_deleted = 0;

ALTER TABLE pages ADD COLUMN ocr_chain jsonb NOT NULL DEFAULT '[]'::jsonb;   -- [{engine,status,confidence,duration_ms}]

-- 流水标准化（M3）：确认时间与原始行
ALTER TABLE bank_imports ADD COLUMN confirmed_at timestamptz;
ALTER TABLE bank_transactions ADD COLUMN raw jsonb NOT NULL DEFAULT '{}'::jsonb;   -- 原始单元格（脱敏后）

-- 合同 / 走访 / 函证抽取结果：facts.kind 新增 confirmation、connected_transaction、control_arrangement、underwriter
ALTER TABLE facts DROP CONSTRAINT IF EXISTS facts_kind_check;
ALTER TABLE facts ADD CONSTRAINT facts_kind_check CHECK (kind IN
  ('shareholder','officer','subsidiary','disclosed_related_party','top_customer','top_supplier',
   'related_transaction','concert_party','voting_proxy','trust_or_platform','cornerstone_investor',
   'inquiry_verification','alias','contract_term','visit_record',
   'confirmation','connected_transaction','control_arrangement','underwriter'));

-- ---------------------------------------------------------------- KYB / 受益所有人（M4）
-- 一次 UBO 计算的最终清单（规则 KYB-01～KYB-03 的输出，按 penetration 结果落库，供 kyb_ubo 底稿引用）。
CREATE TABLE ubo_results (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id            uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id        uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  entity_id         uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,     -- 被穿透的企业
  person_entity_id  uuid REFERENCES entities(id) ON DELETE CASCADE,              -- NULL = 无法识别
  person_name       text NOT NULL,
  ratio             numeric(9,6) NOT NULL DEFAULT 0 CHECK (ratio >= 0 AND ratio <= 1),
  control_type      text NOT NULL CHECK (control_type IN
                    ('equity_25','voting_proxy','concert_action','agreement_control','senior_management_fallback')),
  path              jsonb NOT NULL DEFAULT '[]'::jsonb,          -- [{edge_key, rel_type, ratio}]
  incomplete        boolean NOT NULL DEFAULT false,              -- 股权链中断（UC-3 异常）
  missing_note      text,                                        -- 如"第 2 层股东数据缺失"
  rule_run_id       uuid REFERENCES rule_runs(id) ON DELETE SET NULL,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (person_entity_id IS NOT NULL OR control_type = 'senior_management_fallback')
);
CREATE UNIQUE INDEX ubo_results_uq
  ON ubo_results (project_id, entity_id, COALESCE(person_entity_id, '00000000-0000-0000-0000-000000000000'::uuid), control_type)
  WHERE is_deleted = 0;
CREATE INDEX ubo_results_project_idx ON ubo_results (project_id) WHERE is_deleted = 0;

-- ---------------------------------------------------------------- 评测与微调（M2/M4）
CREATE TABLE eval_datasets (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  suite       text NOT NULL CHECK (suite ~ '^E(10|[1-9])$'),
  version     text NOT NULL,
  path        text NOT NULL,                 -- 仓库内相对路径：eval/datasets/<suite>/<version>/
  case_count  integer NOT NULL DEFAULT 0 CHECK (case_count >= 0),
  sha256      char(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  note        text,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX eval_datasets_uq ON eval_datasets (suite, version) WHERE is_deleted = 0;

ALTER TABLE eval_runs
  ADD COLUMN model_version_id uuid REFERENCES model_versions(id) ON DELETE SET NULL,
  ADD COLUMN dataset_id       uuid REFERENCES eval_datasets(id) ON DELETE SET NULL,
  ADD COLUMN notes            text;

ALTER TABLE extraction_runs
  ADD COLUMN model_version_id uuid REFERENCES model_versions(id) ON DELETE SET NULL;

CREATE TABLE finetune_runs (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code               text NOT NULL,             -- adapter 代码，与 model_versions.code 对应
  base_model         text NOT NULL,
  dataset_version    text NOT NULL,
  adapter_object_key text,
  params             jsonb NOT NULL DEFAULT '{}'::jsonb,
  metrics            jsonb NOT NULL DEFAULT '{}'::jsonb,
  status             text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed')),
  started_at         timestamptz,
  finished_at        timestamptz,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX finetune_runs_code_uq ON finetune_runs (code) WHERE is_deleted = 0;

-- ---------------------------------------------------------------- triggers
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'org_sso_configs','model_versions','model_routes','fault_injections','provider_quota_days',
    'export_items','upload_batches','ocr_runs','ubo_results','eval_datasets','finetune_runs']
  LOOP
    EXECUTE format('CREATE TRIGGER %I_updated_at BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION set_updated_at()', t, t);
  END LOOP;
  FOREACH t IN ARRAY ARRAY['degrade_events','config_changes']
  LOOP
    EXECUTE format('CREATE TRIGGER %I_append_only BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION forbid_mutation()', t, t);
  END LOOP;
END $$;

-- 派生行（ocr_runs）的 org_id 必须等于父文档的 org_id
CREATE TRIGGER ocr_runs_doc_org BEFORE INSERT OR UPDATE ON ocr_runs
  FOR EACH ROW EXECUTE FUNCTION enforce_doc_org();

-- ---------------------------------------------------------------- row level security
DO $$
DECLARE t text;
BEGIN
  -- 严格机构表
  FOREACH t IN ARRAY ARRAY['org_sso_configs','export_items','upload_batches','ocr_runs','ubo_results']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY %I_org ON %I USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id())', t, t);
  END LOOP;
  -- 机构行 + 平台行（org_id IS NULL）：本机构会话看本机构，平台会话只看平台行
  FOREACH t IN ARRAY ARRAY['degrade_events','fault_injections','provider_quota_days','config_changes']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY %I_org ON %I USING (org_id IS NOT DISTINCT FROM app_org_id()) '
                   'WITH CHECK (org_id IS NOT DISTINCT FROM app_org_id())', t, t);
  END LOOP;
END $$;
-- 不启用 RLS（平台级字典/评测/训练，与 rule_sets、eval_runs 同类）：
--   model_versions、model_routes、eval_datasets、finetune_runs

-- ---------------------------------------------------------------- grants
GRANT SELECT ON model_versions, model_routes, eval_datasets TO nexus_app;
GRANT SELECT, INSERT ON degrade_events, config_changes TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON
  org_sso_configs, fault_injections, provider_quota_days, export_items, upload_batches, ocr_runs, ubo_results,
  finetune_runs
TO nexus_app;
