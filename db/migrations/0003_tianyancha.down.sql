-- 0003 down: remove 'tianyancha_mcp' (rows using it are deleted first so the narrower CHECK can be restored).

DELETE FROM registry_facts WHERE provider = 'tianyancha_mcp';
ALTER TABLE registry_facts DROP CONSTRAINT registry_facts_provider_check;
ALTER TABLE registry_facts ADD CONSTRAINT registry_facts_provider_check CHECK (provider IN ('qcc_mcp', 'akshare', 'gleif', 'document', 'fixture'));

DELETE FROM provider_calls WHERE provider = 'tianyancha_mcp';
ALTER TABLE provider_calls DROP CONSTRAINT provider_calls_provider_check;
ALTER TABLE provider_calls ADD CONSTRAINT provider_calls_provider_check CHECK (provider IN ('qcc_mcp', 'akshare', 'gleif', 'deepseek', 'vllm', 'sse', 'szse', 'bse', 'hkex'));

DELETE FROM graph_edges WHERE provider = 'tianyancha_mcp';
ALTER TABLE graph_edges DROP CONSTRAINT graph_edges_provider_check;
ALTER TABLE graph_edges ADD CONSTRAINT graph_edges_provider_check CHECK (provider IN ('document', 'qcc_mcp', 'akshare', 'gleif', 'fixture', 'review'));

DELETE FROM fault_injections WHERE component = 'tianyancha_mcp';
ALTER TABLE fault_injections DROP CONSTRAINT fault_injections_component_check;
ALTER TABLE fault_injections ADD CONSTRAINT fault_injections_component_check CHECK (component IN ('deepseek', 'vllm', 'neo4j', 'model_server', 'mineru', 'qcc_mcp', 'akshare', 'gleif', 'sse', 'szse', 'bse', 'hkex'));

DELETE FROM provider_quota_days WHERE provider = 'tianyancha_mcp';
ALTER TABLE provider_quota_days DROP CONSTRAINT provider_quota_days_provider_check;
ALTER TABLE provider_quota_days ADD CONSTRAINT provider_quota_days_provider_check CHECK (provider IN ('qcc_mcp', 'akshare', 'gleif'));
