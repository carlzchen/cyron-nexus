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
cp .env.example .env          # 填入密钥（.env 不进 git）
```

## 常用命令

| 命令 | 作用 |
|---|---|
| `make ci` | **门禁**：ruff、format 检查、mypy、全部 pytest（含集成测试）、前端 eslint/tsc/vitest |
| `make ci-unit` | 不需要 Docker 的子集（排除 `@pytest.mark.integration`） |
| `make up PROFILE=core` | 启动基础设施 + 服务 + web；`PROFILE=ops` 加 Langfuse；`full` 全部 |
| `make migrate` | 执行 `db/migrations/*.up.sql` 并创建 `nexus_app` 角色 |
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
