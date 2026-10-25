-- Cyron Nexus 0001_init  (PostgreSQL 16 + pgvector)
-- 约定见 planning/data-model.md#约定。永远新增迁移，不修改已合并的迁移。

CREATE EXTENSION IF NOT EXISTS pgcrypto;   -- gen_random_uuid()
CREATE EXTENSION IF NOT EXISTS vector;     -- pgvector

-- ---------------------------------------------------------------- helpers
CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END $$ LANGUAGE plpgsql;

-- 只插入的流水/日志表：禁止 UPDATE 和 DELETE
CREATE OR REPLACE FUNCTION forbid_mutation() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'table % is append-only', TG_TABLE_NAME USING ERRCODE = '42501';
END $$ LANGUAGE plpgsql;

-- 当前请求的机构，由应用在每个事务开始时 SET LOCAL app.org_id
CREATE OR REPLACE FUNCTION app_org_id() RETURNS uuid AS $$
  SELECT nullif(current_setting('app.org_id', true), '')::uuid
$$ LANGUAGE sql STABLE;

-- ---------------------------------------------------------------- identity & access
CREATE TABLE orgs (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code          text NOT NULL CHECK (code ~ '^[a-z0-9][a-z0-9-]{1,62}$'),
  name          text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
  kind          text NOT NULL CHECK (kind IN ('broker','law_firm','audit_firm','bank','payment','pe_vc','other')),
  created_by    text NOT NULL, updated_by text NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted    smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX orgs_code_uq ON orgs (code) WHERE is_deleted = 0;

CREATE TABLE org_settings (
  org_id                       uuid PRIMARY KEY REFERENCES orgs(id) ON DELETE CASCADE,
  allow_cloud_llm_for_private  boolean NOT NULL DEFAULT false,
  private_retention_days       integer NOT NULL DEFAULT 365 CHECK (private_retention_days BETWEEN 1 AND 3650),
  rule_threshold_overrides     jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);

CREATE TABLE users (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id        uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  keycloak_sub  text NOT NULL,
  display_name  text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 100),
  email         text NOT NULL CHECK (email = lower(email)),
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX users_sub_uq   ON users (keycloak_sub) WHERE is_deleted = 0;
CREATE UNIQUE INDEX users_email_uq ON users (org_id, email) WHERE is_deleted = 0;
CREATE INDEX users_org_idx ON users (org_id);

CREATE TABLE project_groups (
  id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id    uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  code      text NOT NULL CHECK (code ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
  name      text NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX project_groups_code_uq ON project_groups (org_id, code) WHERE is_deleted = 0;

CREATE TABLE project_group_members (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id     uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  group_id   uuid NOT NULL REFERENCES project_groups(id) ON DELETE CASCADE,
  user_id    uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX pgm_uq ON project_group_members (group_id, user_id) WHERE is_deleted = 0;
CREATE INDEX pgm_user_idx ON project_group_members (user_id);

-- ---------------------------------------------------------------- entities (graph canonical ids)
CREATE TABLE entities (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id           uuid REFERENCES orgs(id) ON DELETE RESTRICT,     -- NULL = 公开
  kind             text NOT NULL CHECK (kind IN ('company','person','trust','fund')),
  name             text NOT NULL CHECK (length(name) BETWEEN 1 AND 300),
  uscc             text CHECK (uscc ~ '^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$'),
  hk_cr_no         text CHECK (hk_cr_no ~ '^[0-9]{1,10}$'),
  lei              text CHECK (lei ~ '^[A-Z0-9]{18}[0-9]{2}$'),
  person_scope_key text,     -- 人员实体的消解范围：发行人键（同一发行人内才合并）；公司为 NULL
  attrs            jsonb NOT NULL DEFAULT '{}'::jsonb,   -- 成立日期、注册地址等，见 data-model.md
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (kind = 'person' OR person_scope_key IS NULL),
  CHECK (kind <> 'person' OR (uscc IS NULL AND hk_cr_no IS NULL AND lei IS NULL))
);
CREATE UNIQUE INDEX entities_uscc_uq  ON entities (COALESCE(org_id, '00000000-0000-0000-0000-000000000000'::uuid), uscc)     WHERE uscc IS NOT NULL AND is_deleted = 0;
CREATE UNIQUE INDEX entities_hkcr_uq  ON entities (COALESCE(org_id, '00000000-0000-0000-0000-000000000000'::uuid), hk_cr_no) WHERE hk_cr_no IS NOT NULL AND is_deleted = 0;
CREATE UNIQUE INDEX entities_lei_uq   ON entities (COALESCE(org_id, '00000000-0000-0000-0000-000000000000'::uuid), lei)      WHERE lei IS NOT NULL AND is_deleted = 0;
CREATE UNIQUE INDEX entities_person_uq ON entities (COALESCE(org_id, '00000000-0000-0000-0000-000000000000'::uuid), person_scope_key, name)
  WHERE kind = 'person' AND is_deleted = 0;
CREATE INDEX entities_name_idx ON entities (name);
CREATE INDEX entities_org_idx  ON entities (org_id);

CREATE TABLE entity_aliases (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- NULL = 来自公开资料
  entity_id   uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  alias       text NOT NULL CHECK (length(alias) BETWEEN 1 AND 300),
  alias_type  text NOT NULL CHECK (alias_type IN ('full','short','former','english')),
  source_fact_id uuid,       -- FK 在 facts 建表后添加
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX entity_aliases_uq ON entity_aliases (entity_id, alias) WHERE is_deleted = 0;
CREATE INDEX entity_aliases_alias_idx ON entity_aliases (alias);

-- ---------------------------------------------------------------- projects
CREATE TABLE projects (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id           uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  group_id         uuid NOT NULL REFERENCES project_groups(id) ON DELETE RESTRICT,
  scenario         text NOT NULL CHECK (scenario IN ('cn_ipo','hk_ipo','kyb')),
  exchange         text CHECK (exchange IN ('sse','szse','bse','hkex')),
  board            text CHECK (board IN ('star','main','chinext','bse','hk_main')),
  external_ref     text,       -- 交易所审核项目编号；KYB 为 NULL
  issuer_key       text NOT NULL CHECK (length(issuer_key) BETWEEN 1 AND 120), -- '<exchange>:<external_ref>' 或 'kyb:<uscc>'
  issuer_entity_id uuid REFERENCES entities(id) ON DELETE RESTRICT,
  title            text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
  confidentiality  text NOT NULL DEFAULT 'normal' CHECK (confidentiality IN ('normal','restricted')),
  status           text NOT NULL DEFAULT 'created' CHECK (status IN
                   ('created','ingesting','parsing','extracting','enriching','graphing','ruling',
                    'reviewing','drafting','done','partial','failed')),
  degraded_level   smallint NOT NULL DEFAULT 0 CHECK (degraded_level BETWEEN 0 AND 4),
  completeness     text NOT NULL DEFAULT 'complete' CHECK (completeness IN ('complete','incomplete')),
  current_run_no   integer NOT NULL DEFAULT 0 CHECK (current_run_no >= 0),
  status_reason    text,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK ((scenario = 'kyb') = (exchange IS NULL))
);
CREATE UNIQUE INDEX projects_issuer_uq ON projects (org_id, issuer_key) WHERE is_deleted = 0;
CREATE INDEX projects_group_idx ON projects (org_id, group_id, updated_at DESC) WHERE is_deleted = 0;

CREATE TABLE project_runs (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id        uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id    uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  run_no        integer NOT NULL CHECK (run_no >= 1),
  status        text NOT NULL DEFAULT 'running' CHECK (status IN ('running','interrupted','succeeded','failed','cancelled')),
  celery_id     text,
  degrade_reasons jsonb NOT NULL DEFAULT '[]'::jsonb,   -- [{level, component, reason, at}]
  started_at    timestamptz NOT NULL DEFAULT now(),
  finished_at   timestamptz,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX project_runs_uq ON project_runs (project_id, run_no) WHERE is_deleted = 0;
CREATE UNIQUE INDEX project_runs_active_uq ON project_runs (project_id) WHERE status IN ('running','interrupted') AND is_deleted = 0;

CREATE TABLE project_members (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id  uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  member_role text NOT NULL CHECK (member_role IN ('analyst','reviewer')),
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX project_members_uq ON project_members (project_id, user_id, member_role) WHERE is_deleted = 0;
CREATE INDEX project_members_user_idx ON project_members (user_id);

CREATE TABLE project_status_history (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id  uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  from_status text NOT NULL,
  to_status   text NOT NULL,
  reason      text,
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX psh_project_idx ON project_status_history (project_id, created_at);

-- ---------------------------------------------------------------- documents & parsing
CREATE TABLE documents (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id          uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- NULL = 公开文档；上传的私有资料必须有值
  source          text NOT NULL CHECK (source IN ('sse','szse','bse','hkex','upload')),
  doc_type        text NOT NULL CHECK (doc_type IN
                  ('prospectus_filing','prospectus_hearing','prospectus_registration','prospectus_hk','phip',
                   'inquiry_letter','inquiry_response','allotment_result','announcement',
                   'bank_statement','contract','visit_record','confirmation','other')),
  title           text NOT NULL CHECK (length(title) BETWEEN 1 AND 500),
  source_url      text,
  published_at    date,
  object_key      text NOT NULL,
  sha256          char(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  mime_type       text NOT NULL,
  page_count      integer CHECK (page_count >= 0),
  is_synthetic    boolean NOT NULL DEFAULT false,
  description     text,
  retention_until date,
  parse_status    text NOT NULL DEFAULT 'pending' CHECK (parse_status IN ('pending','parsing','parsed','partial','failed')),
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (source <> 'upload' OR org_id IS NOT NULL),
  CHECK (source = 'upload' OR org_id IS NULL)
);
CREATE UNIQUE INDEX documents_public_sha_uq  ON documents (sha256) WHERE org_id IS NULL AND is_deleted = 0;
CREATE UNIQUE INDEX documents_private_sha_uq ON documents (org_id, sha256) WHERE org_id IS NOT NULL AND is_deleted = 0;
CREATE INDEX documents_parse_idx ON documents (parse_status) WHERE is_deleted = 0;

CREATE TABLE project_documents (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id        uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id    uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  document_id   uuid NOT NULL REFERENCES documents(id) ON DELETE RESTRICT,
  inquiry_round smallint CHECK (inquiry_round BETWEEN 1 AND 9),
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX project_documents_uq ON project_documents (project_id, document_id) WHERE is_deleted = 0;
CREATE INDEX project_documents_doc_idx ON project_documents (document_id);

CREATE TABLE pages (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id          uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- 冗余自 documents.org_id，用于 RLS
  document_id     uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  page_no         integer NOT NULL CHECK (page_no >= 1),
  printed_page_no text,
  text            text NOT NULL DEFAULT '',
  text_source     text NOT NULL CHECK (text_source IN ('text_layer','ocr','none')),
  parser          text NOT NULL CHECK (parser IN ('mineru','docling','pymupdf','none')),
  ocr_engine      text CHECK (ocr_engine IN ('mineru','easyocr')),
  ocr_confidence  numeric(4,3) CHECK (ocr_confidence BETWEEN 0 AND 1),
  status          text NOT NULL CHECK (status IN ('ok','low_confidence','needs_manual')),
  image_object_key text,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK ((text_source = 'ocr') = (ocr_engine IS NOT NULL))
);
CREATE UNIQUE INDEX pages_uq ON pages (document_id, page_no) WHERE is_deleted = 0;

CREATE TABLE sections (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id          uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- 冗余自 documents.org_id，用于 RLS
  document_id uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  parent_id   uuid REFERENCES sections(id) ON DELETE CASCADE,
  ordinal     integer NOT NULL CHECK (ordinal >= 0),
  level       smallint NOT NULL CHECK (level BETWEEN 1 AND 6),
  title       text NOT NULL,
  path        text NOT NULL,        -- '第五节 发行人基本情况/七、股本'
  kind        text NOT NULL DEFAULT 'other' CHECK (kind IN
              ('definitions','shareholders','officers','subsidiaries','related_parties','customers_suppliers',
               'related_transactions','cornerstone','connected_transactions','inquiry_question','history_restructuring','other')),
  start_page  integer NOT NULL CHECK (start_page >= 1),
  end_page    integer NOT NULL,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (end_page >= start_page)
);
CREATE UNIQUE INDEX sections_uq ON sections (document_id, ordinal) WHERE is_deleted = 0;
CREATE INDEX sections_kind_idx ON sections (document_id, kind);

CREATE TABLE doc_tables (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id          uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- 冗余自 documents.org_id，用于 RLS
  document_id  uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  section_id   uuid REFERENCES sections(id) ON DELETE SET NULL,
  page_start   integer NOT NULL CHECK (page_start >= 1),
  page_end     integer NOT NULL,
  ordinal      integer NOT NULL CHECK (ordinal >= 0),
  header_rows  smallint NOT NULL DEFAULT 1 CHECK (header_rows >= 0),
  cells        jsonb NOT NULL,       -- [[cell, ...], ...]
  markdown     text NOT NULL,
  structure_ok boolean NOT NULL DEFAULT true,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (page_end >= page_start)
);
CREATE UNIQUE INDEX doc_tables_uq ON doc_tables (document_id, ordinal) WHERE is_deleted = 0;

CREATE TABLE chunks (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id          uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- 冗余自 documents.org_id，用于 RLS
  document_id uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  section_id  uuid REFERENCES sections(id) ON DELETE SET NULL,
  ordinal     integer NOT NULL CHECK (ordinal >= 0),
  page_start  integer NOT NULL CHECK (page_start >= 1),
  page_end    integer NOT NULL,
  is_table    boolean NOT NULL DEFAULT false,
  is_ocr      boolean NOT NULL DEFAULT false,
  text        text NOT NULL,
  token_count integer NOT NULL CHECK (token_count > 0),
  bm25_tokens text NOT NULL,        -- jieba 分词后空格拼接
  tsv         tsvector GENERATED ALWAYS AS (to_tsvector('simple', bm25_tokens)) STORED,
  embedding   vector(1024),         -- bge-m3 dense；NULL = 尚未向量化或 model-server 降级
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (page_end >= page_start)
);
CREATE UNIQUE INDEX chunks_uq ON chunks (document_id, ordinal) WHERE is_deleted = 0;
CREATE INDEX chunks_tsv_idx ON chunks USING gin (tsv);
CREATE INDEX chunks_emb_idx ON chunks USING hnsw (embedding vector_cosine_ops);

-- ---------------------------------------------------------------- pipeline tasks (idempotency, DLQ)
CREATE TABLE pipeline_tasks (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id       uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id   uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  run_no       integer NOT NULL CHECK (run_no >= 1),
  step         text NOT NULL CHECK (step IN ('ingest','parse','extract','resolve','enrich','graph','rules','draft','vault_import')),
  document_id  uuid REFERENCES documents(id) ON DELETE SET NULL,   -- 按文档的步骤（parse/extract）必填
  task_key     text NOT NULL,       -- 见 contracts/tasks.yaml
  status       text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed','dead','skipped','cancelled')),
  error_code   text CHECK (error_code IN ('http_error','timeout','circuit_open','parse_failed','llm_output_invalid',
                                          'local_model_unavailable','upstream_unavailable','oom','internal')),
  result       jsonb,               -- succeeded 时保存返回值（幂等直接返回）
  attempts     smallint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  celery_id    text,
  last_error   text,
  started_at   timestamptz,
  finished_at  timestamptz,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX pipeline_tasks_key_uq ON pipeline_tasks (task_key) WHERE is_deleted = 0;
CREATE INDEX pipeline_tasks_project_idx ON pipeline_tasks (project_id, status);

-- ---------------------------------------------------------------- extraction
CREATE TABLE extraction_runs (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id         uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id     uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  document_id    uuid NOT NULL REFERENCES documents(id) ON DELETE RESTRICT,
  fact_kind      text NOT NULL,
  model          text NOT NULL,
  prompt_version text NOT NULL,
  chunk_count    integer NOT NULL DEFAULT 0 CHECK (chunk_count >= 0),
  status         text NOT NULL DEFAULT 'running' CHECK (status IN ('running','succeeded','failed')),
  degraded_level smallint NOT NULL DEFAULT 0 CHECK (degraded_level BETWEEN 0 AND 4),
  langfuse_trace_id text,
  started_at     timestamptz NOT NULL DEFAULT now(),
  finished_at    timestamptz,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE INDEX extraction_runs_doc_idx ON extraction_runs (document_id, fact_kind, started_at DESC);

CREATE TABLE facts (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id            uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- 与 documents.org_id 一致
  document_id       uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  extraction_run_id uuid NOT NULL REFERENCES extraction_runs(id) ON DELETE RESTRICT,
  kind              text NOT NULL CHECK (kind IN
                    ('shareholder','officer','subsidiary','disclosed_related_party','top_customer','top_supplier',
                     'related_transaction','concert_party','voting_proxy','trust_or_platform','cornerstone_investor',
                     'inquiry_verification','alias','contract_term','visit_record')),
  subject_entity_id uuid REFERENCES entities(id) ON DELETE SET NULL,
  object_entity_id  uuid REFERENCES entities(id) ON DELETE SET NULL,
  payload           jsonb NOT NULL,        -- 按 kind 的 JSON schema，见 contracts/types
  quote             text NOT NULL CHECK (length(quote) BETWEEN 1 AND 2000),
  page_start        integer NOT NULL CHECK (page_start >= 1),
  page_end          integer NOT NULL,
  verify_status     text NOT NULL CHECK (verify_status IN ('verified','verified_fuzzy','unverified')),
  similarity        numeric(4,3) CHECK (similarity BETWEEN 0 AND 1),
  conflict          boolean NOT NULL DEFAULT false,
  merge_key         text NOT NULL,         -- '<kind>:<subject>:<object>:<field-key>' 用于 map-reduce 合并
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (page_end >= page_start AND page_end - page_start <= 1)
);
CREATE INDEX facts_doc_kind_idx ON facts (document_id, kind) WHERE is_deleted = 0;
CREATE INDEX facts_subject_idx  ON facts (subject_entity_id);
CREATE INDEX facts_object_idx   ON facts (object_entity_id);
CREATE INDEX facts_merge_idx    ON facts (document_id, merge_key);

ALTER TABLE entity_aliases
  ADD CONSTRAINT entity_aliases_fact_fk FOREIGN KEY (source_fact_id) REFERENCES facts(id) ON DELETE SET NULL;

CREATE TABLE entity_candidates (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- 任一实体为私有时必须有值
  entity_a_id uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  entity_b_id uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  kind        text NOT NULL CHECK (kind IN ('possibly_same_person','possibly_same_company')),
  confidence  numeric(4,3) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  evidence    jsonb NOT NULL,           -- [{reason, fact_id}]
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (entity_a_id < entity_b_id)
);
CREATE UNIQUE INDEX entity_candidates_uq ON entity_candidates (entity_a_id, entity_b_id, kind) WHERE is_deleted = 0;

-- 机构私有：复核确认的同一人/同一公司
CREATE TABLE entity_links (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  candidate_id uuid NOT NULL REFERENCES entity_candidates(id) ON DELETE RESTRICT,
  link_type   text NOT NULL CHECK (link_type IN ('same_person','same_company')),
  review_id   uuid NOT NULL,            -- FK 在 reviews 建表后添加
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX entity_links_uq ON entity_links (org_id, candidate_id) WHERE is_deleted = 0;

-- ---------------------------------------------------------------- registry
CREATE TABLE registry_facts (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- 实体为私有时必须等于实体的 org_id
  entity_id   uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  provider    text NOT NULL CHECK (provider IN ('qcc_mcp','akshare','gleif','document','fixture')),
  fact_kind   text NOT NULL CHECK (fact_kind IN ('basic','shareholder','officer','investment','ubo','parent','change_record')),
  payload     jsonb NOT NULL,
  raw_digest  char(64) NOT NULL CHECK (raw_digest ~ '^[0-9a-f]{64}$'),
  queried_at  timestamptz NOT NULL,
  valid_until timestamptz NOT NULL,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (valid_until > queried_at)
);
CREATE INDEX registry_facts_lookup_idx ON registry_facts (entity_id, fact_kind, provider, queried_at DESC) WHERE is_deleted = 0;

CREATE TABLE provider_calls (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id  uuid REFERENCES projects(id) ON DELETE SET NULL,
  provider    text NOT NULL CHECK (provider IN ('qcc_mcp','akshare','gleif','deepseek','vllm','sse','szse','bse','hkex')),
  operation   text NOT NULL,
  outcome     text NOT NULL CHECK (outcome IN ('ok','error','rate_limited','quota_exhausted','circuit_open')),
  cost_units  numeric(12,4) NOT NULL DEFAULT 0 CHECK (cost_units >= 0),
  latency_ms  integer CHECK (latency_ms >= 0),
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX provider_calls_day_idx ON provider_calls (provider, created_at DESC);
CREATE INDEX provider_calls_org_idx ON provider_calls (org_id, created_at DESC);

-- ---------------------------------------------------------------- graph snapshot (Neo4j 降级用)
CREATE TABLE graph_edges (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id         uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- NULL = 公开
  edge_key       text NOT NULL,      -- sha256(src|dst|rel_type|discriminator)
  src_entity_id  uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  dst_entity_id  uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  rel_type       text NOT NULL CHECK (rel_type IN
                 ('HOLDS','DIRECTOR_OF','SUPERVISOR_OF','EXECUTIVE_OF','LEGAL_REP_OF','CUSTOMER_OF','SUPPLIER_OF',
                  'ACTS_IN_CONCERT','VOTING_PROXY','FAMILY_OF','CONTROLS','SAME_ADDRESS','SAME_CONTACT',
                  'POSSIBLY_SAME_PERSON','POSSIBLY_SAME_COMPANY','SAME_PERSON','SAME_COMPANY')),
  strength       text NOT NULL CHECK (strength IN ('strong','weak')),
  props          jsonb NOT NULL DEFAULT '{}'::jsonb,
  fact_ids       uuid[] NOT NULL DEFAULT '{}',
  provider       text NOT NULL CHECK (provider IN ('document','qcc_mcp','akshare','gleif','fixture','review')),
  as_of          date,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (src_entity_id <> dst_entity_id)
);
CREATE UNIQUE INDEX graph_edges_key_uq ON graph_edges (edge_key) WHERE is_deleted = 0;
CREATE INDEX graph_edges_src_idx ON graph_edges (src_entity_id) WHERE is_deleted = 0;
CREATE INDEX graph_edges_dst_idx ON graph_edges (dst_entity_id) WHERE is_deleted = 0;

-- ---------------------------------------------------------------- rules & flags & reviews
CREATE TABLE rule_sets (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code         text NOT NULL CHECK (code IN ('cn_ipo','cn_private','hk_14a','hk_cornerstone','kyb_ubo')),
  version      text NOT NULL CHECK (version ~ '^[0-9]+\.[0-9]+\.[0-9]+$'),
  definition   text NOT NULL,       -- YAML 原文
  sha256       char(64) NOT NULL,
  is_active    boolean NOT NULL DEFAULT false,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX rule_sets_ver_uq    ON rule_sets (code, version) WHERE is_deleted = 0;
CREATE UNIQUE INDEX rule_sets_active_uq ON rule_sets (code) WHERE is_active AND is_deleted = 0;

CREATE TABLE rule_runs (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id         uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id     uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  rule_set_id    uuid NOT NULL REFERENCES rule_sets(id) ON DELETE RESTRICT,
  status         text NOT NULL DEFAULT 'running' CHECK (status IN ('running','succeeded','failed')),
  degraded_level smallint NOT NULL DEFAULT 0 CHECK (degraded_level BETWEEN 0 AND 4),
  graph_backend  text NOT NULL CHECK (graph_backend IN ('neo4j','pg_snapshot')),
  coverage       jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {<rule_id>: {targets, targets_with_data, layers:{provider:n}, data_insufficient}}
  started_at     timestamptz NOT NULL DEFAULT now(),
  finished_at    timestamptz,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE INDEX rule_runs_project_idx ON rule_runs (project_id, started_at DESC);

CREATE TABLE flags (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id            uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id        uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  rule_run_id       uuid NOT NULL REFERENCES rule_runs(id) ON DELETE RESTRICT,
  rule_id           text NOT NULL CHECK (rule_id ~ '^[A-Z]{2,4}-[0-9]{2}$'),
  rule_version      text NOT NULL,
  severity          text NOT NULL CHECK (severity IN ('high','medium','low','info')),
  outcome           text NOT NULL CHECK (outcome IN ('hit','data_insufficient')),
  subject_entity_id uuid REFERENCES entities(id) ON DELETE RESTRICT,
  object_entity_id  uuid REFERENCES entities(id) ON DELETE RESTRICT,
  path              jsonb NOT NULL DEFAULT '[]'::jsonb,   -- [{edge_key, rel_type, src, dst, fact_ids, provider}]
  evidence          jsonb NOT NULL DEFAULT '[]'::jsonb,   -- [{fact_id | txn_id, document_id, page, quote}]
  sac_refs          text[] NOT NULL DEFAULT '{}',
  missing_requirements text[] NOT NULL DEFAULT '{}',  -- outcome = data_insufficient 时缺失的事实类型
  review_status     text NOT NULL DEFAULT 'open' CHECK (review_status IN ('open','confirmed','dismissed')),
  degraded_level    smallint NOT NULL DEFAULT 0 CHECK (degraded_level BETWEEN 0 AND 4),
  dedupe_key        text NOT NULL,    -- '<rule_id>:<subject>:<object>'
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX flags_dedupe_uq ON flags (project_id, dedupe_key) WHERE is_deleted = 0;
CREATE INDEX flags_list_idx ON flags (project_id, review_status, severity) WHERE is_deleted = 0;

CREATE TABLE reviews (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id  uuid NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
  target_type text NOT NULL CHECK (target_type IN ('flag','entity_candidate','export','project')),
  target_id   uuid NOT NULL,
  decision    text NOT NULL CHECK (decision IN ('confirm','dismiss','comment','acknowledge','approve_export','complete_review')),
  dismiss_category text CHECK (dismiss_category IN ('already_disclosed','different_person','registry_no_relation','extraction_error','other')),
  reason      text NOT NULL CHECK (length(reason) BETWEEN 1 AND 4000),
  reviewer_id uuid NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  created_by  text NOT NULL,
  CHECK ((decision = 'dismiss') = (dismiss_category IS NOT NULL)),
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX reviews_target_idx ON reviews (target_type, target_id, created_at);
CREATE INDEX reviews_project_idx ON reviews (project_id, created_at);

ALTER TABLE entity_links
  ADD CONSTRAINT entity_links_review_fk FOREIGN KEY (review_id) REFERENCES reviews(id) ON DELETE RESTRICT;

-- ---------------------------------------------------------------- templates & exports
CREATE TABLE dd_templates (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id          uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- NULL = 内置
  code            text NOT NULL CHECK (code ~ '^[a-z0-9_]{2,40}$'),
  kind            text NOT NULL CHECK (kind IN ('sac_ipo','cicpa_1323','kyb_ubo','generic_dd','custom')),
  name            text NOT NULL,
  version         integer NOT NULL CHECK (version >= 1),
  docx_object_key text NOT NULL,
  mapping_yaml    text NOT NULL,
  validation      jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {ok: bool, errors: [...]}
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX dd_templates_builtin_uq ON dd_templates (code, version) WHERE org_id IS NULL AND is_deleted = 0;
CREATE UNIQUE INDEX dd_templates_org_uq     ON dd_templates (org_id, code, version) WHERE org_id IS NOT NULL AND is_deleted = 0;

CREATE TABLE exports (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id          uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id      uuid NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
  template_id     uuid NOT NULL REFERENCES dd_templates(id) ON DELETE RESTRICT,
  status          text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','building','awaiting_approval','approved','failed')),
  object_key      text,
  manifest        jsonb,
  manifest_sha256 char(64),
  degraded_level  smallint NOT NULL DEFAULT 0 CHECK (degraded_level BETWEEN 0 AND 4),
  error           text,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (status NOT IN ('awaiting_approval','approved') OR (object_key IS NOT NULL AND manifest_sha256 IS NOT NULL))
);
CREATE INDEX exports_project_idx ON exports (project_id, created_at DESC);

-- ---------------------------------------------------------------- case Q&A
CREATE TABLE qa_sessions (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id  uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  user_id     uuid NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  flag_id     uuid REFERENCES flags(id) ON DELETE SET NULL,
  title       text NOT NULL DEFAULT '',
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE INDEX qa_sessions_user_idx ON qa_sessions (project_id, user_id, updated_at DESC) WHERE is_deleted = 0;

CREATE TABLE qa_messages (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id          uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  session_id      uuid NOT NULL REFERENCES qa_sessions(id) ON DELETE RESTRICT,
  role            text NOT NULL CHECK (role IN ('user','assistant')),
  content         text NOT NULL,
  rewritten_query text,
  linked_entities jsonb NOT NULL DEFAULT '[]'::jsonb,
  citations       jsonb NOT NULL DEFAULT '[]'::jsonb,   -- [{document_id, page, quote, chunk_id}]
  dropped_sentences smallint NOT NULL DEFAULT 0 CHECK (dropped_sentences >= 0),
  degraded_level  smallint NOT NULL DEFAULT 0 CHECK (degraded_level BETWEEN 0 AND 4),
  created_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX qa_messages_session_idx ON qa_messages (session_id, created_at);

-- ---------------------------------------------------------------- private data (vault)
CREATE TABLE bank_statement_mappings (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid REFERENCES orgs(id) ON DELETE RESTRICT,   -- NULL = 内置
  bank_code   text NOT NULL CHECK (bank_code ~ '^[a-z0-9_]{2,40}$'),
  name        text NOT NULL,
  version     integer NOT NULL CHECK (version >= 1),
  mapping     jsonb NOT NULL,       -- {header_row, columns:{txn_at, amount|debit/credit, balance, counterparty_name, ...}, date_formats:[...]}
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX bsm_builtin_uq ON bank_statement_mappings (bank_code, version) WHERE org_id IS NULL AND is_deleted = 0;
CREATE UNIQUE INDEX bsm_org_uq     ON bank_statement_mappings (org_id, bank_code, version) WHERE org_id IS NOT NULL AND is_deleted = 0;

CREATE TABLE bank_accounts (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id           uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id       uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  holder_entity_id uuid REFERENCES entities(id) ON DELETE SET NULL,
  holder_name      text NOT NULL,
  account_type     text NOT NULL CHECK (account_type IN ('corporate','personal')),
  bank_name        text NOT NULL,
  account_no_enc   bytea NOT NULL,     -- 应用层 AES-256-GCM 加密
  account_no_hash  char(64) NOT NULL,  -- HMAC-SHA256，用于去重和配对，不可逆
  account_last4    char(4) NOT NULL CHECK (account_last4 ~ '^[0-9A-Za-z]{4}$'),
  currency         char(3) NOT NULL DEFAULT 'CNY' CHECK (currency ~ '^[A-Z]{3}$'),
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX bank_accounts_uq ON bank_accounts (project_id, account_no_hash) WHERE is_deleted = 0;

CREATE TABLE bank_imports (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id           uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id       uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  document_id      uuid NOT NULL REFERENCES documents(id) ON DELETE RESTRICT,
  account_id       uuid REFERENCES bank_accounts(id) ON DELETE RESTRICT,
  mapping_id       uuid REFERENCES bank_statement_mappings(id) ON DELETE RESTRICT,
  proposed_mapping jsonb,               -- LLM 建议的映射（未知格式）
  status           text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','confirmed','imported','failed')),
  confirmed_by     uuid REFERENCES users(id) ON DELETE RESTRICT,
  row_count        integer NOT NULL DEFAULT 0 CHECK (row_count >= 0),
  balance_breaks   integer NOT NULL DEFAULT 0 CHECK (balance_breaks >= 0),
  error            text,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1)),
  CHECK (status NOT IN ('confirmed','imported') OR (confirmed_by IS NOT NULL AND account_id IS NOT NULL))
);
CREATE UNIQUE INDEX bank_imports_doc_uq ON bank_imports (document_id) WHERE is_deleted = 0;

CREATE TABLE bank_transactions (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id                 uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  project_id             uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  account_id             uuid NOT NULL REFERENCES bank_accounts(id) ON DELETE CASCADE,
  import_id              uuid NOT NULL REFERENCES bank_imports(id) ON DELETE CASCADE,
  txn_at                 timestamptz NOT NULL,
  amount                 numeric(20,2) NOT NULL CHECK (amount > 0),
  direction              text NOT NULL CHECK (direction IN ('in','out')),
  balance                numeric(20,2),
  currency               char(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
  counterparty_name      text,
  counterparty_acct_enc  bytea,
  counterparty_acct_hash char(64),
  counterparty_last4     char(4),
  counterparty_entity_id uuid REFERENCES entities(id) ON DELETE SET NULL,
  summary                text,
  source_row             integer NOT NULL CHECK (source_row >= 1),
  balance_ok             boolean NOT NULL DEFAULT true,
  paired_txn_id          uuid REFERENCES bank_transactions(id) ON DELETE SET NULL,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE UNIQUE INDEX bank_txn_row_uq ON bank_transactions (import_id, source_row) WHERE is_deleted = 0;
CREATE INDEX bank_txn_project_time_idx ON bank_transactions (project_id, txn_at) WHERE is_deleted = 0;
CREATE INDEX bank_txn_cp_entity_idx ON bank_transactions (counterparty_entity_id) WHERE is_deleted = 0;
CREATE INDEX bank_txn_cp_hash_idx ON bank_transactions (counterparty_acct_hash) WHERE is_deleted = 0;

-- ---------------------------------------------------------------- audit & eval
CREATE TABLE audit_logs (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id      uuid REFERENCES orgs(id) ON DELETE RESTRICT,
  actor       text NOT NULL,
  action      text NOT NULL,
  target_type text NOT NULL,
  target_id   text,
  result      text NOT NULL CHECK (result IN ('ok','denied','error')),
  detail      jsonb NOT NULL DEFAULT '{}'::jsonb,
  trace_id    text,
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_logs_org_idx ON audit_logs (org_id, created_at DESC);
CREATE INDEX audit_logs_target_idx ON audit_logs (target_type, target_id);

CREATE TABLE eval_runs (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  suite       text NOT NULL CHECK (suite ~ '^E(10|[1-9])$'),
  dataset_version text NOT NULL,
  git_sha     char(40),
  config      jsonb NOT NULL DEFAULT '{}'::jsonb,
  metrics     jsonb NOT NULL DEFAULT '{}'::jsonb,
  status      text NOT NULL DEFAULT 'running' CHECK (status IN ('running','succeeded','failed')),
  started_at  timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz,
  created_by text NOT NULL, updated_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  is_deleted smallint NOT NULL DEFAULT 0 CHECK (is_deleted IN (0,1))
);
CREATE INDEX eval_runs_suite_idx ON eval_runs (suite, started_at DESC);

CREATE TABLE eval_cases (
  id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id    uuid NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
  case_key  text NOT NULL,
  expected  jsonb NOT NULL,
  actual    jsonb,
  passed    boolean NOT NULL,
  note      text,
  created_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX eval_cases_uq ON eval_cases (run_id, case_key);

-- ---------------------------------------------------------------- triggers
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'orgs','org_settings','users','project_groups','project_group_members','entities','entity_aliases',
    'projects','project_runs','project_members','documents','project_documents','pages','sections','doc_tables','chunks',
    'pipeline_tasks','extraction_runs','facts','entity_candidates','entity_links','registry_facts',
    'graph_edges','rule_sets','rule_runs','flags','dd_templates','exports','qa_sessions',
    'bank_statement_mappings','bank_accounts','bank_imports','bank_transactions','eval_runs']
  LOOP
    EXECUTE format('CREATE TRIGGER %I_updated_at BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION set_updated_at()', t, t);
  END LOOP;
  FOREACH t IN ARRAY ARRAY['project_status_history','provider_calls','reviews','qa_messages','audit_logs','eval_cases']
  LOOP
    EXECUTE format('CREATE TRIGGER %I_append_only BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION forbid_mutation()', t, t);
  END LOOP;
END $$;

-- ---------------------------------------------------------------- org consistency triggers
-- 派生行的 org_id 必须等于父文档的 org_id（防止私有派生数据被写成公开）
CREATE OR REPLACE FUNCTION enforce_doc_org() RETURNS trigger AS $$
DECLARE d uuid;
BEGIN
  SELECT org_id INTO d FROM documents WHERE id = NEW.document_id;
  IF NEW.org_id IS DISTINCT FROM d THEN
    RAISE EXCEPTION '%.org_id must equal documents.org_id', TG_TABLE_NAME USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;

-- 涉及私有实体的边/候选/工商事实必须带 org_id，且只能是该实体所属机构
CREATE OR REPLACE FUNCTION enforce_entity_org() RETURNS trigger AS $$
DECLARE ids uuid[]; bad int;
BEGIN
  IF TG_TABLE_NAME = 'graph_edges' THEN ids := ARRAY[NEW.src_entity_id, NEW.dst_entity_id];
  ELSIF TG_TABLE_NAME = 'entity_candidates' THEN ids := ARRAY[NEW.entity_a_id, NEW.entity_b_id];
  ELSE ids := ARRAY[NEW.entity_id];
  END IF;
  SELECT count(*) INTO bad FROM entities e
   WHERE e.id = ANY(ids) AND e.org_id IS NOT NULL AND e.org_id IS DISTINCT FROM NEW.org_id;
  IF bad > 0 THEN
    RAISE EXCEPTION '%.org_id must equal the owning org of private entities', TG_TABLE_NAME USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['pages','sections','doc_tables','chunks','facts'] LOOP
    EXECUTE format('CREATE TRIGGER %I_doc_org BEFORE INSERT OR UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION enforce_doc_org()', t, t);
  END LOOP;
  FOREACH t IN ARRAY ARRAY['graph_edges','entity_candidates','registry_facts'] LOOP
    EXECUTE format('CREATE TRIGGER %I_entity_org BEFORE INSERT OR UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION enforce_entity_org()', t, t);
  END LOOP;
END $$;

-- ---------------------------------------------------------------- row level security
-- 应用连接角色 nexus_app（非 owner、非 superuser）。表 owner 为 nexus_owner（非 superuser），并 FORCE RLS。
-- 机构会话：SET LOCAL app.org_id = '<uuid>'；平台会话：不设置（app_org_id() IS NULL）。
DO $$
DECLARE t text;
BEGIN
  -- 严格机构表：只能读写本机构
  FOREACH t IN ARRAY ARRAY[
    'org_settings','users','project_groups','project_group_members','projects','project_runs','project_members',
    'project_status_history','project_documents','pipeline_tasks','extraction_runs','entity_links',
    'rule_runs','flags','reviews','exports','qa_sessions','qa_messages',
    'bank_accounts','bank_imports','bank_transactions']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY %I_org ON %I USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id())', t, t);
  END LOOP;
  -- 公开 + 本机构：读公开和本机构；写只能写"与会话同类"的行
  --   机构会话只能写本机构私有行；平台会话（无 app.org_id）只能写公开行（org_id IS NULL）
  FOREACH t IN ARRAY ARRAY['documents','pages','sections','doc_tables','chunks','facts','entities','entity_aliases',
                           'entity_candidates','graph_edges','registry_facts','dd_templates','bank_statement_mappings']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY %I_read ON %I FOR SELECT USING (org_id IS NULL OR org_id = app_org_id())', t, t);
    EXECUTE format('CREATE POLICY %I_ins ON %I FOR INSERT WITH CHECK (org_id IS NOT DISTINCT FROM app_org_id())', t, t);
    EXECUTE format('CREATE POLICY %I_upd ON %I FOR UPDATE USING (org_id IS NOT DISTINCT FROM app_org_id()) WITH CHECK (org_id IS NOT DISTINCT FROM app_org_id())', t, t);
    EXECUTE format('CREATE POLICY %I_del ON %I FOR DELETE USING (org_id IS NOT DISTINCT FROM app_org_id())', t, t);
  END LOOP;
  -- 计量和审计：本机构行；平台会话只看到平台行
  FOREACH t IN ARRAY ARRAY['provider_calls','audit_logs'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY %I_org ON %I USING (org_id IS NOT DISTINCT FROM app_org_id()) WITH CHECK (org_id IS NOT DISTINCT FROM app_org_id())', t, t);
  END LOOP;
END $$;
-- 不启用 RLS：orgs、rule_sets（应用只读）、eval_runs、eval_cases（平台评测）。

-- ---------------------------------------------------------------- LangGraph checkpoint schema
CREATE SCHEMA IF NOT EXISTS langgraph;

-- ---------------------------------------------------------------- grants（nexus_app 由 nexus_common.db.migrate 在执行迁移前创建）
GRANT USAGE ON SCHEMA public, langgraph TO nexus_app;
GRANT SELECT ON orgs, rule_sets TO nexus_app;
GRANT SELECT, INSERT ON audit_logs, project_status_history, provider_calls, reviews, qa_messages, eval_cases TO nexus_app;
DO $$
DECLARE t text;
BEGIN
  FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public'
           AND tablename NOT IN ('orgs','rule_sets','audit_logs','project_status_history','provider_calls','reviews',
                                 'qa_messages','eval_cases','schema_migrations')
  LOOP
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO nexus_app', t);
  END LOOP;
END $$;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA langgraph TO nexus_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA langgraph GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO nexus_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA langgraph GRANT USAGE, SELECT ON SEQUENCES TO nexus_app;
