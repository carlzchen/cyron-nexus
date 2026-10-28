"""Hand-maintained constants mirrored from contracts/tasks.yaml and architecture.md. Planner-owned."""

QUEUES: tuple[str, ...] = (
    "ingest", "parse", "extract", "resolve", "registry", "graph", "agent_run", "agent_control", "vault",
)

TASK_NAMES: dict[str, str] = {
    "ingest.collect_project": "ingest",
    "parse.parse_document": "parse",
    "extract.extract_document": "extract",
    "extract.resolve_project": "resolve",
    "registry.enrich_project": "registry",
    "graph.build_project": "graph",
    "agent.run_project": "agent_run",
    "agent.resume_project": "agent_control",
    "agent.refresh_private_kyb": "agent_control",
    # M3 private documents, M2 export package, M4 evaluation (contracts/tasks.yaml).
    "vault.import_document": "vault",
    "vault.purge_expired": "vault",
    "extract.extract_private_document": "extract",
    "agent.draft_export": "agent_control",
    "eval.run_suite": "agent_control",
}

BREAKER_NAMES: tuple[str, ...] = (
    "deepseek", "vllm", "neo4j", "model_server", "mineru", "qcc_mcp", "tianyancha_mcp", "sse", "szse", "bse", "hkex",
    # M2–M4 dependencies: OPA policy, Nacos config, akshare market data, GLEIF registry.
    "opa", "nacos", "akshare", "gleif",
)

DEGRADE_LEVELS: dict[int, str] = {
    0: "normal",
    1: "qa reranker off",
    2: "registry skips qcc",
    3: "local llm for extraction / pg graph snapshot",
    4: "generation paused",
}
