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
    #: Host:port that browsers reach MinIO at. Presigned URLs are signed for this host (the signature covers
    #: it), so inside containers it must differ from minio_endpoint (minio:9000). Empty = minio_endpoint.
    minio_public_endpoint: str = ""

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
    #: legacy / v1 = self-hosted MinerU; cloud = mineru.net precise-parse API (public documents only:
    #: private file bytes never leave the deployment, see parse_worker.tasks).
    #: Sanctions screening: OpenSanctions "sanctions" collection (OFAC, UN, EU, UK, MOFCOM, ...),
    #: CC BY-NC 4.0 — non-commercial use only; a commercial deployment needs a data licence.
    screening_url: str = "https://data.opensanctions.org/datasets/latest/sanctions/targets.simple.csv"
    screening_cache_dir: str = "/cache/screening"
    screening_max_age_h: float = Field(default=24.0, gt=0)
    screening_fuzzy_cutoff: float = Field(default=92.0, ge=50, le=100)
    mineru_protocol: Literal["legacy", "v1", "cloud"] = "legacy"
    mineru_api_key: SecretStr = SecretStr("")
    mineru_cloud_url: str = "https://mineru.net"
    mineru_cloud_model: Literal["pipeline", "vlm"] = "vlm"
    mineru_cloud_max_pages: int = Field(default=200, ge=1)  # per uploaded file (API limit)
    mineru_cloud_timeout_s: float = Field(default=1800.0, gt=0)
    mineru_cloud_poll_s: float = Field(default=5.0, gt=0)
    mineru_tier: Literal["basic", "flash", "standard"] = "basic"
    opa_url: str = "http://localhost:8181"
    nacos_url: str = "http://localhost:8848"

    # configuration center (M3)
    nacos_username: str = "nacos"
    nacos_password: SecretStr = SecretStr("")
    nacos_namespace: str = "public"
    degrade_poll_interval_s: int = Field(default=30, ge=1)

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
    vllm_model: str = "qwen3-1.7b-4bit"  # M4 local base model name on the vLLM server
    local_model_required: bool = False  # true -> private data may only use the local model

    # exports & private uploads (M2–M3)
    export_max_bytes: int = Field(default=524288000, ge=1)  # 500 MiB zip limit
    private_max_upload_bytes: int = Field(default=104857600, ge=1)  # 100 MiB per file
    upload_max_files: int = Field(default=20, ge=1)
    ocr_confidence_threshold: float = Field(default=0.80, ge=0, le=1)

    # resilience defaults
    breaker_fail_max: int = Field(default=5, ge=1)
    breaker_reset_timeout_s: int = Field(default=30, ge=1)
    http_connect_timeout_s: float = 5.0
    http_read_timeout_s: float = 60.0
    exchange_concurrency: int = Field(default=4, ge=1, le=4)

    # external data providers
    qcc_api_key: SecretStr = SecretStr("")
    #: Tianyancha MCP (official https://mcp.tianyancha.com/mcp with Authorization key, or a hosted endpoint such
    #: as ModelScope whose URL is itself the credential -> keep it in .env). Free plan: registration data only.
    tianyancha_api_key: SecretStr = SecretStr("")
    tianyancha_mcp_url: str = "https://mcp.tianyancha.com/mcp"
    tianyancha_daily_quota: int = 200
    tianyancha_rate_per_min: int = Field(default=20, ge=1)
    qcc_daily_quota: int = 500
    qcc_rate_per_min: int = Field(default=20, ge=1)
    akshare_enabled: bool = True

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
        # M2: OIDC mode delegates authorisation decisions to OPA; never start without a decision point.
        if self.env == "prod" and self.auth_mode == "oidc" and not self.opa_url.strip():
            problems.append("NEXUS_OPA_URL must be set when NEXUS_AUTH_MODE is oidc in prod")
        if problems:
            raise ValueError("; ".join(problems))
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
