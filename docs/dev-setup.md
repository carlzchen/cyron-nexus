# 本地开发环境

## 前置

| 工具 | 版本 | 安装 |
|---|---|---|
| uv | ≥ 0.12 | `brew install uv` |
| Node.js | ≥ 22 | `brew install node` |
| Docker Desktop | 运行中 | 集成测试（testcontainers）和 compose 都需要 |
| opencode（只有派发 DeepSeek 时需要） | 最新 | `npm i -g opencode-ai`，然后 `opencode auth login` |

```bash
uv sync --all-packages        # Python 全部包 + 开发依赖（锁定在 uv.lock）
cd web && npm ci && cd ..     # 前端依赖（锁定在 web/package-lock.json）
make env                      # 生成带随机密钥的 .env（不进 git）；再手动填 DeepSeek / 企查查 key
```

## 常用命令

| 命令 | 作用 |
|---|---|
| `make ci` | **门禁**：ruff、format 检查、mypy、全部 pytest（含集成测试）、前端 eslint/tsc/vitest |
| `make ci-unit` | 不需要 Docker 的子集（排除 `@pytest.mark.integration`） |
| `make up` | 启动 core（基础设施 + 一次性 migrate + 服务 + web）；`make up PROFILES="core ops"` 加 Langfuse |
| `make bootstrap` | 单独重跑一次性初始化（角色、迁移、LangGraph schema、规则集、Neo4j 约束、MinIO 桶），幂等 |
| `make dev-token ORG=broker-a ROLES=analyst,reviewer GROUPS=g1 SUB=alice` | 生成 M1 dev JWT |
| `make model-server` | 本机启动 bge-m3 / reranker 服务（端口 8100，MPS） |
| `make contracts` | 规划者专用：从 `contracts/*.yaml` 重新生成 Pydantic 和 TS 类型 |

## 端口

见 `planning/architecture.md` 第 3 节。所有地址通过 `NEXUS_*_URL` 环境变量配置。

## 测试约定（多个 worker 同时在本机跑 `make ci`）

1. **不写死端口、库名、临时路径**。需要数据库、Redis、RabbitMQ、Neo4j 时，请求共享 fixture：`pg_urls`、`redis_url`、`rabbitmq_url`、`neo4j_conf`（`nexus_common.testing.fixtures`，已在根目录 `conftest.py` 注册）。它们按需启动容器、使用随机端口、会话结束自动删除。
2. 用到容器的测试必须标记 `@pytest.mark.integration`。
3. `pg_urls` 已执行全部迁移；测试用 `nexus_app` 角色连接（RLS 生效），需要绕过 RLS 准备数据时用 `pg_urls["owner"]`。
4. 每个测试自己造数据，用 `uuid4()` 生成机构、项目，避免和同一会话中其他测试冲突；不要依赖测试执行顺序。
5. LLM 一律 `FakeLLM`（`NEXUS_LLM_FAKE=true` 已由 fixtures 设置）；外部 HTTP 用 `respx`；交易所接口用 `services/ingest/tests/fixtures/` 下的录制响应。
6. 时间用 `time-machine` 冻结；临时文件用 `tmp_path`。
7. 测试文件命名 `test_*.py`；pytest 使用 `--import-mode=importlib`，测试目录**不要**放 `__init__.py`。

## 本机原生进程

- model_server：`make model-server`（首次运行会从 `~/models/bge-m3`、`~/models/bge-reranker-v2-m3` 加载，需要 `uv sync --extra models`）。
- MinerU（可选）：按 MinerU 官方文档安装后 `mineru-api --port 8300`；不可用时 parse_worker 自动降级。
- vLLM（M4）：`brew install vllm-project/vllm-metal/vllm-metal`，`vllm serve` 端口 8200。

## 内存预算

Docker Desktop → Settings → Resources → Memory 设为 **8 GB**（本机 16 GB）。各容器都有 `mem_limit`：

| 组 | 合计上限 |
|---|---|
| 基础设施（postgres 768M、redis 320M、rabbitmq 512M、minio 384M、neo4j 1280M） | ≈ 3.2 GB |
| 服务（gateway、ingest、registry、graph、rules、agent 各 256–320M；5 个 worker；parse-worker 2.3 GB） | ≈ 5.0 GB 上限，常驻约 3 GB |
| web（vite） | 512M |
| ops（clickhouse 1.5G、langfuse 1.3G） | ≈ 2.8 GB |

`core` 常驻约 6–6.5 GB，可以跑；**`core + ops` 会接近上限**，录 demo 时关掉 web 或减少 worker。
宿主机上的 model_server（bge-m3 + reranker，fp16 约 2.3 GB）、MinerU、vLLM 不要同时开。

parse-worker 用 `-c 1 --max-memory-per-child`；即使被 OOM 杀掉，quorum 队列的 `x-delivery-limit=3` 会让同一份文件最多重投 3 次，然后进死信，不会卡死队列。
