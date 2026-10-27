DROP INDEX IF EXISTS rule_runs_ubo_latest_idx;
ALTER TABLE rule_runs DROP COLUMN IF EXISTS ubo_layers, DROP COLUMN IF EXISTS ubo_cycles_truncated,
  DROP COLUMN IF EXISTS ubo_incomplete, DROP COLUMN IF EXISTS ubo_revision, DROP COLUMN IF EXISTS ubo_entity_id;
ALTER TABLE projects DROP COLUMN IF EXISTS ubo_revision;
