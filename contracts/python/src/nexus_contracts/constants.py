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
}

BREAKER_NAMES: tuple[str, ...] = (
    "deepseek", "vllm", "neo4j", "model_server", "mineru", "qcc_mcp", "sse", "szse", "bse", "hkex",
)

DEGRADE_LEVELS: dict[int, str] = {
    0: "normal",
    1: "qa reranker off",
    2: "registry skips qcc",
    3: "local llm for extraction / pg graph snapshot",
    4: "generation paused",
}
