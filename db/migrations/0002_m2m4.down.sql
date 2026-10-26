-- Cyron Nexus 0002_m2m4 回滚：先删依赖后建的对象，再还原被修改的列与 CHECK。
-- 顺序与 0002_m2m4.up.sql 相反；执行后 0001 的对象必须保持原样（已有 test_planner_migrations 跑 up→down→up）。

-- 还原 facts.kind（先删新值，再加回 0001 的取值集合）
ALTER TABLE facts DROP CONSTRAINT IF EXISTS facts_kind_check;
ALTER TABLE facts ADD CONSTRAINT facts_kind_check CHECK (kind IN
  ('shareholder','officer','subsidiary','disclosed_related_party','top_customer','top_supplier',
   'related_transaction','concert_party','voting_proxy','trust_or_platform','cornerstone_investor',
   'inquiry_verification','alias','contract_term','visit_record'));

-- 被修改的列
ALTER TABLE extraction_runs DROP COLUMN IF EXISTS model_version_id;

ALTER TABLE eval_runs
  DROP COLUMN IF EXISTS notes,
  DROP COLUMN IF EXISTS dataset_id,
  DROP COLUMN IF EXISTS model_version_id;

ALTER TABLE bank_transactions DROP COLUMN IF EXISTS raw;
ALTER TABLE bank_imports DROP COLUMN IF EXISTS confirmed_at;
ALTER TABLE pages DROP COLUMN IF EXISTS ocr_chain;

ALTER TABLE documents
  DROP COLUMN IF EXISTS physical_deleted_at,
  DROP COLUMN IF EXISTS source_note,
  DROP COLUMN IF EXISTS upload_batch_id;

ALTER TABLE exports
  DROP COLUMN IF EXISTS approved_at,
  DROP COLUMN IF EXISTS approved_by,
  DROP COLUMN IF EXISTS item_counts,
  DROP COLUMN IF EXISTS template_version;

ALTER TABLE projects DROP COLUMN IF EXISTS template_id;

ALTER TABLE dd_templates
  DROP COLUMN IF EXISTS status,
  DROP COLUMN IF EXISTS placeholders,
  DROP COLUMN IF EXISTS source_filename;

ALTER TABLE users
  DROP COLUMN IF EXISTS last_login_at,
  DROP COLUMN IF EXISTS is_active;

-- 新表（依赖反序）
DROP TABLE IF EXISTS finetune_runs;
DROP TABLE IF EXISTS eval_datasets;
DROP TABLE IF EXISTS ubo_results;
DROP TABLE IF EXISTS ocr_runs;
DROP TABLE IF EXISTS upload_batches;
DROP TABLE IF EXISTS export_items;
DROP TABLE IF EXISTS provider_quota_days;
DROP TABLE IF EXISTS config_changes;
DROP TABLE IF EXISTS fault_injections;
DROP TABLE IF EXISTS degrade_events;
DROP TABLE IF EXISTS model_routes;
DROP TABLE IF EXISTS model_versions;
DROP TABLE IF EXISTS org_sso_configs;
