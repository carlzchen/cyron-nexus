-- 0003: Tianyancha MCP as a registry provider (2026-10-27). Adds 'tianyancha_mcp' wherever 'qcc_mcp' is allowed.

ALTER TABLE registry_facts DROP CONSTRAINT registry_facts_provider_check;
ALTER TABLE registry_facts ADD CONSTRAINT registry_facts_provider_check CHECK (provider IN ('qcc_mcp', 'akshare', 'gleif', 'document', 'fixture', 'tianyancha_mcp'));

ALTER TABLE provider_calls DROP CONSTRAINT provider_calls_provider_check;
ALTER TABLE provider_calls ADD CONSTRAINT provider_calls_provider_check CHECK (provider IN ('qcc_mcp', 'akshare', 'gleif', 'deepseek', 'vllm', 'sse', 'szse', 'bse', 'hkex', 'tianyancha_mcp'));

ALTER TABLE graph_edges DROP CONSTRAINT graph_edges_provider_check;
ALTER TABLE graph_edges ADD CONSTRAINT graph_edges_provider_check CHECK (provider IN ('document', 'qcc_mcp', 'akshare', 'gleif', 'fixture', 'review', 'tianyancha_mcp'));

ALTER TABLE fault_injections DROP CONSTRAINT fault_injections_component_check;
ALTER TABLE fault_injections ADD CONSTRAINT fault_injections_component_check CHECK (component IN ('deepseek', 'vllm', 'neo4j', 'model_server', 'mineru', 'qcc_mcp', 'akshare', 'gleif', 'sse', 'szse', 'bse', 'hkex', 'tianyancha_mcp'));

ALTER TABLE provider_quota_days DROP CONSTRAINT provider_quota_days_provider_check;
ALTER TABLE provider_quota_days ADD CONSTRAINT provider_quota_days_provider_check CHECK (provider IN ('qcc_mcp', 'akshare', 'gleif', 'tianyancha_mcp'));
