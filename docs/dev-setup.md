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

- model_server：`make model-server`（首次运行会从 `~/models/bge-m3`、`~/models/bge-reranker-v2-m3` 加载，需要 `uv sync --extra models`）。模型在第一次 `/embed` 或 `/rerank` 请求时才加载，之前 `/readyz` 返回 503；预热可 `curl -X POST :8100/embed`。
- MinerU（可选，本机安装）：`mineru-kit api-server --host 127.0.0.1 --port 8300 --tier basic`，运行目录 `~/nexus-services/mineru/{runtime,data}`，由 LaunchAgent `local.cyron-nexus.mineru` 管理（`launchctl print gui/$(id -u)/local.cyron-nexus.mineru`）。compose 的 parse-worker 已固定 `NEXUS_MINERU_PROTOCOL=v1`（mineru-kit 只提供 `/v1` API）；MinerU 不可用时 parse_worker 自动降级。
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

## macOS 上 localhost 导致 MinIO 集成测试超时

如果 `test_presigned_get_on_private_bucket_is_capped_at_60_seconds` 在读取签名链接时超时，而同一服务用 `127.0.0.1` 可以访问，可让 testcontainers 返回明确的 IPv4 主机地址：

```bash
TESTCONTAINERS_HOST_OVERRIDE=127.0.0.1 make ci
```

该设置保留测试容器的随机端口、原始断言和私有链接的 60 秒上限，不连接开发栈的固定端口。2026-10-27 本机复验：`localhost` 健康检查超时，`127.0.0.1` 返回 200；指定 IPv4 后 MinIO 测试 12/12 通过。

本机未安装 `opa` CLI 时，pytest 会跳过 Rego 策略套件。可以使用已安装的 OPA 镜像单独补跑（在仓库根目录执行）：

```bash
docker run --rm --network none -v "$PWD/deploy/opa:/policies:ro" openpolicyagent/opa:1.0.0 test /policies
```


## 企业账号登录的本地 UAT（T102）

在已有 core 开发栈上，显式应用已验证的身份服务覆盖配置：

```bash
docker compose --env-file .env -f deploy/compose/docker-compose.yml -f deploy/compose/uat-auth.compose.yml --profile auth up -d --no-deps keycloak
# 等待 http://127.0.0.1:8080/realms/nexus/.well-known/openid-configuration 返回 200
docker compose --env-file .env -f deploy/compose/docker-compose.yml -f deploy/compose/uat-auth.compose.yml --profile core up -d --no-deps gateway web
```

访问 http://127.0.0.1:5173/login，点击企业账号登录。预置本地身份由 deploy/compose/keycloak/nexus-realm.json 定义：analyst-broker-a、admin-bank-b、platform-admin；仅供本机开发，不用于生产。对应 broker-a/g1、bank-b/g2、platform 机构需要先存在。现有 scripts/demo/seed.py 的固定 demo-analyst/demo-reviewer 身份不能直接复用到另一机构，会触发 RLS；不要绕过 RLS 或移动原有用户。

web 使用 VITE_AUTH_MODE=oidc、VITE_OIDC_ISSUER、VITE_OIDC_CLIENT_ID；gateway 使用 NEXUS_AUTH_MODE=oidc。只改前端模式并不会配置后端。生产构建缺少身份配置时应提示配置问题；开发调试入口仅在 dev 模式提供。

令牌不放进 URL；回调中的 code 立即清理，state/verifier 单次使用，ID token 校验签名/issuer/audience/nonce/expiry，并经网关 /me 验证机构身份。访问令牌仅在当前标签页 sessionStorage 中保存，不保存 refresh token；过期后重新认证，不实现静默刷新。退出同时清理本地状态并向 Keycloak POST 退出。

Keycloak 此处使用开发模式。H2 数据保存在 compose 命名卷 `nexus_keycloak-data`（挂到 `/opt/keycloak/data/h2`），重建容器不会丢用户和会话；realm 只在空库时导入，所以重置身份数据用 `docker volume rm nexus_keycloak-data` 后再起 keycloak 即可。生产身份服务、凭据、TLS 与持久化部署需要单独上线验收。

## 端到端出报告（底稿包）

前置条件：

1. 项目已复核：所有 `hit` 红旗 confirm/dismiss，`data_insufficient` 红旗 acknowledge，没有 pending 的疑似同一人/同一公司候选。
2. 一个**不是项目创建者 / analyst 成员**、且在本项目复核人名单里的 reviewer（四眼原则）。本地预置身份：`analyst-broker-a` 与 `reviewer-broker-a`（密码均为 `nexus-dev`）；把 reviewer 以 `reviewer` 角色加入项目成员后才能复核和批准导出。

一条命令跑完（复核 → 生成 → 批准 → 下载并复验 SHA-256）：

```bash
uv run python scripts/demo/report_flow.py --project-id <项目 uuid> --template sac_ipo
```

只复验一个已批准的包：

```bash
uv run python scripts/demo/report_flow.py --project-id <项目 uuid> --export-id <导出 uuid> --out export.zip
```

也可以在界面里走同一条路径：项目 → 核查提示（逐条确认/驳回/确认数据不足）→ 候选复核 → 项目概览「完成复核」→ 底稿导出（新建、批准、下载）。

导出是**后台任务**：新建后立即返回（状态 `pending`，任务领取后 `building`），前端每 3 秒轮询，大项目约 10 分钟；期间可以关掉页面，回来继续看。draft 任务在 `agent-control-worker` 上运行（1g 内存、并发 1）。

## 扫描页/低置信页的 VLM 重解析

MinerU 的 `basic` tier 只做版面/OCR，扫描件或手写页会留下 `needs_manual`。需要把这类页交给 MinerU 2.5 VLM 时：

1. `~/Library/LaunchAgents/local.cyron-nexus.mineru.plist` 里 `--tier` 改为 `standard`，然后
   `launchctl bootout gui/$(id -u)/local.cyron-nexus.mineru && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.cyron-nexus.mineru.plist`；
2. parse-worker 设 `NEXUS_MINERU_TIER=standard`（compose 已默认标准档）；
3. **本地 embedding 服务必须在跑**（否则解析在写 chunks 时会卡住/失败）：`make model-server`，并用
   `POST /embed` 预热；
4. 在项目里发起新一轮 run，parse 节点会重新解析仍为 `partial`/待处理的文档。

注意：standard 会显著变慢（整份文档逐页 VLM），大文档可能几十分钟；只对确有必要重解析的项目使用。
