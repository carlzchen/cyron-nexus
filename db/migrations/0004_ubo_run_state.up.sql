-- Persist whole-run UBO completeness and serialize revisions without holding a transaction during graph I/O.
ALTER TABLE projects ADD COLUMN ubo_revision bigint NOT NULL DEFAULT 0 CHECK (ubo_revision >= 0);
ALTER TABLE rule_runs
  ADD COLUMN ubo_entity_id uuid REFERENCES entities(id) ON DELETE RESTRICT,
  ADD COLUMN ubo_revision bigint CHECK (ubo_revision > 0),
  ADD COLUMN ubo_incomplete boolean,
  ADD COLUMN ubo_cycles_truncated boolean,
  ADD COLUMN ubo_layers jsonb;
CREATE INDEX rule_runs_ubo_latest_idx ON rule_runs (project_id, ubo_entity_id, ubo_revision DESC)
  WHERE is_deleted = 0 AND ubo_revision IS NOT NULL;
