"""Print a .env with random secrets (make env). API keys for DeepSeek / QCC are left empty."""

import base64
import os
import secrets


def tok(n: int = 32) -> str:
    return secrets.token_urlsafe(n)


vals = {
    "NEXUS_DEEPSEEK_API_KEY": "",
    "NEXUS_QCC_API_KEY": "",
    "NEXUS_DATA_KEY": base64.b64encode(os.urandom(32)).decode(),
    "NEXUS_DEV_JWT_SECRET": tok(),
    "NEXUS_SERVICE_TOKEN": tok(),
    "NEXUS_LANGFUSE_PUBLIC_KEY": "pk-lf-" + secrets.token_hex(16),
    "NEXUS_LANGFUSE_SECRET_KEY": "sk-lf-" + secrets.token_hex(16),
    "PG_SUPERUSER_PASSWORD": tok(),
    "NEXUS_OWNER_DB_PASSWORD": tok(),
    "NEXUS_APP_DB_PASSWORD": tok(),
    "LANGFUSE_DB_PASSWORD": tok(),
    "REDIS_PASSWORD": tok(),
    "RABBITMQ_PASSWORD": tok(),
    "NEO4J_PASSWORD": tok(),
    "MINIO_ROOT_PASSWORD": tok(),
    "MINIO_KMS_KEY": base64.b64encode(os.urandom(32)).decode(),
    "CLICKHOUSE_PASSWORD": tok(),
    "LANGFUSE_NEXTAUTH_SECRET": tok(),
    "LANGFUSE_SALT": tok(),
    "LANGFUSE_ENCRYPTION_KEY": secrets.token_hex(32),
}
for k, v in vals.items():
    print(f"{k}={v}")
