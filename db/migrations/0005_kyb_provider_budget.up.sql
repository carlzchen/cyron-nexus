-- Count billable registry tool attempts per KYB project run, including retries and worker restarts.
ALTER TABLE project_runs ADD COLUMN kyb_provider_calls integer NOT NULL DEFAULT 0
  CHECK (kyb_provider_calls >= 0);
