"""Root conftest: shared fixtures for every service (architecture.md section 8)."""

import os

# Tests must never touch the developer's running stack or real keys (final review, 2026-10-26): settings read the
# repo-root .env, and the default Redis URL is the compose Redis, whose circuit-breaker state leaked into unit tests.
# Container fixtures (pg_urls, redis_url, ...) override these for integration tests.
os.environ["NEXUS_REDIS_URL"] = "redis://127.0.0.1:1/0"
os.environ["NEXUS_DEEPSEEK_API_KEY"] = ""
os.environ["NEXUS_QCC_API_KEY"] = ""
os.environ["NEXUS_TIANYANCHA_API_KEY"] = ""
os.environ["NEXUS_MINERU_API_KEY"] = ""
os.environ["NEXUS_MINERU_PROTOCOL"] = "legacy"
os.environ.setdefault("NEXUS_LLM_FAKE", "true")

pytest_plugins = ["nexus_common.testing.fixtures"]
