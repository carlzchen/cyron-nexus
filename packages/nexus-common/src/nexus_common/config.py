"""Single source of environment configuration (prefix NEXUS_). Planner-owned."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEXUS_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    service_name: str = "unknown"

    # databases & brokers
    database_url: str = "postgresql+psycopg://nexus_app:nexus_app@localhost:5432/nexus"
    # bootstrap-only (compose service `migrate`); never given to application containers
    database_owner_url: str = ""
    database_superuser_url: str = ""
    owner_db_password: SecretStr = SecretStr("")
    app_db_password: SecretStr = SecretStr("")
    langfuse_db_password: SecretStr = SecretStr("")
    redis_url: str = "redis://localhost:6379/0"
    broker_url: str = "amqp://nexus:nexus@localhost:5672//"
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: SecretStr = SecretStr("nexus-neo4j")

    # object storage
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "nexus"
    minio_secret_key: SecretStr = SecretStr("nexus-minio")
    minio_secure: bool = False

    # service URLs (architecture.md section 3)
    gateway_url: str = "http://localhost:8000"
    ingest_url: str = "http://localhost:8001"
    registry_url: str = "http://localhost:8002"
    graph_url: str = "http://localhost:8003"
    rules_url: str = "http://localhost:8004"
    agent_url: str = "http://localhost:8005"
    vault_url: str = "http://localhost:8006"
    model_server_url: str = "http://localhost:8100"
    vllm_url: str = "http://localhost:8200/v1"
    mineru_url: str = "http://localhost:8300"

    # auth
    auth_mode: Literal["dev", "oidc"] = "dev"
    dev_jwt_secret: SecretStr = SecretStr("")
    jwt_audience: str = "nexus"
    oidc_issuer: str = ""
    oidc_jwks_url: str = ""
    service_token: SecretStr = SecretStr("")

    # crypto
    data_key: SecretStr = SecretStr("")  # base64 32 bytes; required when handling private data

    # llm
    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_base_url: str = "https://api.deepseek.com"
    llm_fake: bool = False  # tests set True -> nexus_common.llm uses FakeLLM
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = SecretStr("")

    # resilience defaults
    breaker_fail_max: int = Field(default=5, ge=1)
    breaker_reset_timeout_s: int = Field(default=30, ge=1)
    http_connect_timeout_s: float = 5.0
    http_read_timeout_s: float = 60.0
    exchange_concurrency: int = Field(default=4, ge=1, le=4)

    # external data providers
    qcc_api_key: SecretStr = SecretStr("")
    qcc_daily_quota: int = 500

    # logging
    log_level: str = "INFO"
    log_json: bool = True

    @model_validator(mode="after")
    def _fail_closed(self) -> Settings:
        """Refuse to start with missing or weak secrets outside tests (security review S1)."""
        if self.env == "test":
            return self
        problems = []
        if len(self.dev_jwt_secret.get_secret_value()) < 32 and self.auth_mode == "dev":
            problems.append("NEXUS_DEV_JWT_SECRET must be >= 32 chars")
        if len(self.service_token.get_secret_value()) < 24:
            problems.append("NEXUS_SERVICE_TOKEN must be >= 24 chars")
        if self.env == "prod" and self.auth_mode != "oidc":
            problems.append("NEXUS_AUTH_MODE must be oidc in prod")
        if problems:
            raise ValueError("; ".join(problems))
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
