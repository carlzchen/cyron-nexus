# 架构

> 对应 spec v1.1、`planning/data-model.md`。本文件是 worker 的实现依据：模块边界、分层、横切机制（鉴权、机构上下文、日志、降级、重试、LLM 路由）的**唯一写法**都在这里定死。
>
> **契约按里程碑分批定义**：本次提交覆盖 M1 的全部接口和任务；M2–M4 的契约在对应波次派发前由规划者新增（新增文件或新增路径，不修改已合并的 M1 契约）。数据模型已覆盖全部里程碑。

## 1. 技术栈

| 层 | 选型 | 版本约束 |
|---|---|---|
| 语言 | Python 3.12 | 全部后端服务、worker、评测 |
| 包管理 | uv workspace（单仓多包），`uv.lock` 锁定 | worker 不得改依赖 |
| Web 框架 | FastAPI + Uvicorn，**同步**路由（`def`，不用 `async def`） | 理由：数据库、Neo4j、Celery 客户端都用同步驱动，避免混用事件循环；吞吐量对本项目不是瓶颈 |
| ORM / DB | SQLAlchemy 2.0（同步，`Mapped[]` 声明式）+ psycopg 3 + pgvector-python | 不用 Alembic，迁移是 `db/migrations/*.sql` |
| 校验 | Pydantic v2；对外/内部 API 的模型由契约生成（`contracts/python/nexus_contracts/`） | 生成物只能由规划者重新生成 |
| 队列 | Celery 5 + RabbitMQ（broker）+ Redis（result backend） | |
| 图 | Neo4j 5 + 官方 `neo4j` Python 驱动 | |
| 对象存储 | MinIO + `minio` Python 客户端 | |
| LLM | LiteLLM（统一调用 DeepSeek 和本地 vLLM 的 OpenAI 兼容接口）；LangGraph + langgraph-checkpoint-postgres；DeepAgents（M2） | |
| 解析 | PyMuPDF；Docling；MinerU 通过本机 `mineru-api` HTTP 调用 | OCR 依赖在 M3 加入 |
| 检索 | jieba + rank-bm25；bge-m3 / bge-reranker-v2-m3 通过本机 `model-server` HTTP 调用 | |
| 前端 | React 18 + TypeScript + Vite + Ant Design 5 + TanStack Query + React Router + Cytoscape.js；API 类型由 `openapi-typescript` 生成，请求用 `openapi-fetch` | |
| 可观测性 | loguru（JSON）、prometheus-client、Langfuse | |
| 韧性 | pybreaker（熔断，状态存 Redis）、tenacity（重试）、Redis 令牌桶（Lua） | |
| 测试 | pytest、testcontainers（Postgres/Neo4j/Redis/RabbitMQ）、respx（httpx mock）、time-machine、schemathesis；前端 vitest + Testing Library + MSW | |
| 质量 | ruff（lint + format check）、mypy（`strict = false`，但 `disallow_untyped_defs = true`）；前端 eslint + `tsc --noEmit` | |

## 2. 仓库结构

```
pyproject.toml                 uv workspace 根：工具配置、开发依赖、workspace 成员
uv.lock
Makefile                       test / lint / ci / contracts / seed / up / down
contracts/
  openapi.yaml                 对外 API（gateway，/api/v1）——M1
  internal.yaml                服务间 API（按路径前缀区分服务）——M1：ingest、registry、graph、rules、agent、model_server
  rulesets/                    规则集 YAML（规划者维护；rules 服务启动时加载）
  tasks.yaml                   Celery 任务契约（名称、队列、参数、返回、幂等键、超时、重试）
  types/
    facts.schema.json          每种事实 payload 的 JSON Schema
    registry.schema.json       工商事实 payload 的 JSON Schema
    ruleset.schema.json        规则集 YAML 的 JSON Schema
    llm/extraction.schema.json LLM 抽取输出的 JSON Schema
  python/src/nexus_contracts/  generated/api.py、generated/internal.py 由 make contracts 生成；constants.py 手写（队列、任务名、熔断器名）
  ts/api.d.ts                  由 openapi 生成的 TypeScript 类型（make contracts）
db/migrations/                 SQL 迁移
packages/
  nexus-common/                共享库：配置、DB 会话与 repository 基类、鉴权上下文、日志、指标、熔断、限流、锁、
                               降级、LLM 路由、存储、加密、Celery 应用、错误模型、HTTP 客户端
services/
  gateway/                     对外 API；鉴权；ABAC；聚合
  ingest/                      交易所采集（FastAPI + Celery 任务）
  parse_worker/                解析、章节树、检索切片（Celery）
  extract_worker/              抽取、校验、实体消解（Celery）
  registry/                    工商数据链（FastAPI + Celery）
  graph/                       Neo4j 与 PG 快照（FastAPI + Celery）
  rules/                       规则引擎（FastAPI）
  agent/                       LangGraph 编排（FastAPI + Celery）
  vault/                       私有资料（M3，本次只有目录和 README）
native/
  model_server/                本机 bge-m3 / reranker 服务（FastAPI，MPS）
web/                           React 前端
eval/                          评测脚本与数据集（M2 起）
finetune/                      MLX QLoRA（M4）
deploy/
  compose/docker-compose.yml   profiles: core / ops / full（auth 在 M2 加入）；集成测试不用 compose，用 testcontainers
  compose/env/                 各服务的非敏感环境默认值
  k8s/                         M4
docs/dev-setup.md
```

每个 Python 服务的内部结构**统一**：

```
services/<svc>/
  pyproject.toml               包名 nexus-<svc>，依赖只能是 workspace 根锁定的
  README.md                    职责、对外接口、依赖的契约
  src/nexus_<svc>/
    __init__.py
    app.py                     FastAPI 应用工厂 create_app()（骨架已写好：挂载 health/metrics、注册 routers）
    routers/                   每个资源一个文件；骨架已建空 router 并在 app.py 注册
    tasks.py                   Celery 任务（名称必须与 contracts/tasks.yaml 一致）
    service/                   业务逻辑（纯函数 / 类，不依赖 FastAPI）
    repo/                      数据访问（继承 nexus_common.db.Repository）
    adapters/                  外部系统适配器（交易所、企查查、MinerU……）
  tests/
    unit/                      不依赖容器
    integration/               依赖 testcontainers（标记 @pytest.mark.integration）
    conftest.py                骨架提供：app client、fake auth、db fixture
```

**分层规则**：routers → service → repo / adapters。routers 只做参数解析、权限依赖和响应转换；service 不 import FastAPI；repo 不含业务判断；adapters 不访问数据库。跨服务只能通过 HTTP（`contracts/internal/*.yaml`）或 Celery 任务（`contracts/tasks.yaml`），**禁止 import 其他服务的包**。

## 3. 服务与端口

| 服务 | 进程 | 端口（compose core） | 说明 |
|---|---|---|---|
| gateway | uvicorn | 8000 | 唯一对外；`/api/v1/*` |
| ingest | uvicorn + celery（队列 `ingest`） | 8001 | |
| parse_worker | celery（队列 `parse`） | — | |
| extract_worker | celery（队列 `extract`、`resolve`） | — | |
| registry | uvicorn + celery（队列 `registry`） | 8002 | |
| graph | uvicorn + celery（队列 `graph`） | 8003 | |
| rules | uvicorn | 8004 | |
| agent | uvicorn + celery（队列 `agent_run`：threads 池跑 LangGraph；`agent_control`：resume、重跑规则） | 8005 | 两个队列分开，避免长运行占满槽位后 resume 饿死 |
| vault | uvicorn + celery（队列 `vault`） | 8006 | M3 |
| web | vite dev 5173（compose 同样是 vite dev） | 5173 | 只在 edge 网络，访问不到内部服务 |
| model_server | 本机 uvicorn，只监听 127.0.0.1 | 8100 | `host.docker.internal:8100`；需要服务令牌 |
| vLLM | 本机 `vllm serve` | 8200 | M4 |
| mineru-api | 本机 | 8300 | 可选；不可用时降级 |
| postgres / neo4j / redis / rabbitmq / minio | 容器 | 5432 / 7687(7474) / 6379 / 5672(15672) / 9000(9001) | |

服务地址通过环境变量注入（`NEXUS_<SVC>_URL`），**代码中不得写死**。宿主机只发布 127.0.0.1 端口；内部服务 8001–8006 不发布。

**机密与启动（review O1/O3/S1/S2）**：所有密钥在仓库根目录 `.env`（`make env` 生成），compose 用 `--env-file .env` 插值并作为 env_file 注入。
`Settings` 在 env≠test 时对缺失或过短的 JWT 密钥、服务令牌直接拒绝启动。数据库角色：`postgres`（superuser，只给一次性 `migrate` 服务）→
`nexus_owner`（表 owner，非 superuser，FORCE RLS 对它同样生效）→ `nexus_app`（应用连接）。业务容器拿不到 superuser 和 owner 连接串。
首次启动：`make env` → `make up`（`migrate` 服务先执行 `nexus_common.bootstrap`：角色、迁移、LangGraph schema、规则集、Neo4j 约束、MinIO 桶，完成后其他服务才启动）。

## 4. 横切机制（全部在 nexus-common，服务只调用，不自己实现）

### 4.1 配置

`nexus_common.config.Settings`（pydantic-settings）：所有环境变量的唯一读取入口，前缀 `NEXUS_`。字段清单见 `packages/nexus-common/README.md` 和 `.env.example`。服务用 `get_settings()`（lru_cache）。

### 4.2 鉴权与请求上下文

- 子资源归属（review S6）：gateway 统一用 `load_in_project(project_id, kind, id)` 加载路径中的子资源，不属于该项目一律对应 *_NOT_FOUND。
- 内部服务（review S5）：必须校验 project.org_id = principal.org_id，entity / edge 属于该项目子图。M2 起 Principal 改为 gateway 签发的短时 JWT。
- 对外请求：gateway 校验 `Authorization: Bearer <JWT>`。
  - M1：`NEXUS_AUTH_MODE=dev`，JWT 用 HS256 + `NEXUS_DEV_JWT_SECRET` 签名，`make dev-token` 生成；claim 结构与 Keycloak 完全一致。
  - M2：`NEXUS_AUTH_MODE=oidc`，RS256 + Keycloak JWKS。切换只改 `nexus_common.auth.verifier`。
- JWT claims（契约）：`sub`、`org_code`、`realm_access.roles`（`platform_admin|org_admin|analyst|reviewer`）、`groups`（项目组 code 列表）、`exp`、`aud=nexus`。
- gateway 解析后得到 `nexus_common.auth.Principal(user_id, org_id, org_code, roles, group_codes)`，通过 FastAPI 依赖 `principal()` 注入。
- 服务间调用（契约 `contracts/internal.yaml`）：gateway → 内部服务时带 `X-Nexus-Principal`（Principal 的 JSON，base64url）和 `X-Nexus-Service-Token`（共享密钥 `NEXUS_SERVICE_TOKEN`，M2 换成 Keycloak client credentials）。内部服务用 `nexus_common.auth.internal_principal()` 依赖读取，**没有有效 service token 一律 401**。
- Celery 任务参数里带 `org_id` 和 `actor`（`user:<id>` 或 `svc:<name>`），任务内用 `nexus_common.context.task_context(org_id, actor, trace_id)` 建立上下文。
- ABAC（M1 在 gateway 代码中实现 P1、P2；M2 迁到 OPA 并补齐 P3–P5）：唯一入口 `services/gateway/src/nexus_gateway/authz.py::authorize(principal, action, project)`。无权访问项目统一返回 **404 `PROJECT_NOT_FOUND`**（不泄露存在性）；缺角色返回 403 `FORBIDDEN`。

### 4.3 数据库会话与 RLS

- `nexus_common.db.session_scope(org_id: UUID | None)`：上下文管理器，开启事务并 `SET LOCAL app.org_id`；退出时提交或回滚。**业务代码不得自行创建 engine 或 connection**。
- `org_id=None` 只允许平台任务使用（例如采集公开文档）；此时只能读写 `org_id IS NULL` 的公开行。
- `nexus_common.db.Repository[Model]`：提供 `get`、`list`（自动加 `is_deleted = 0`）、`soft_delete`、`upsert(conflict_index, values)`，并自动填写 `created_by`/`updated_by`（来自上下文 actor）。
- ORM 模型：**全部定义在 `nexus_common.models`**（骨架阶段由规划者按 data-model 一次性写好，worker 不改）。理由：多个服务共享表，避免各写一份。
- 连接角色 `nexus_app`（非 owner）；迁移用 `nexus_owner`。`make migrate` 执行 `db/migrations/*.up.sql`。

### 4.4 错误模型

- 所有 HTTP 错误使用 RFC 9457 `application/problem+json`：`{type, title, status, code, detail, trace_id, errors?}`，`code` 为大写蛇形错误码，**全部列在 `contracts/openapi.yaml#/components/schemas/ErrorCode`**，不得新增未列出的码。
- 服务内抛 `nexus_common.errors.NexusError(code, status, detail)`，由 `nexus_common.http.install_error_handlers(app)` 统一转换（骨架已在 `create_app()` 安装）。
- 请求体校验失败：422 `VALIDATION_ERROR`，`errors` 为字段级列表。

### 4.5 日志、trace、指标

- `nexus_common.observability.setup_logging(service_name)`（规划者已实现；`create_service_app` 和 Celery `setup_logging` 信号都会调用）：loguru JSON 输出到 stdout，接管标准 logging（uvicorn、celery、httpx、langchain）；每行带 `service`、`trace_id`、`org_id`、`project_id`、`task_id`、`actor`；内置脱敏过滤器（身份证号、手机号、银行卡号正则）。
- trace_id：gateway 从 `X-Request-ID` 读取或生成（uuid4 hex），通过 `X-Request-ID` 头和 Celery 任务头传递；同一个 trace_id 作为 Langfuse trace id。
- 指标：每个 HTTP 服务暴露 `/metrics`（Prometheus）；`nexus_common.observability.metrics` 预定义指标（`nexus_http_requests_total`、`nexus_http_request_seconds`、`nexus_breaker_state`、`nexus_degrade_events_total`、`nexus_provider_quota_remaining`、`nexus_celery_task_seconds`）。服务不得自定义同名指标。
- 健康检查：`/healthz`（进程存活）、`/readyz`（依赖可用），骨架已实现框架，服务注册自己的 readiness 检查函数。

### 4.6 韧性

- 熔断：`nexus_common.resilience.breaker(name)` 返回共享状态（Redis）的 pybreaker；名称固定：`deepseek`、`vllm`、`neo4j`、`model_server`、`mineru`、`qcc_mcp`、`sse`、`szse`、`bse`、`hkex`。参数（fail_max、reset_timeout）从配置读取。
- 重试：`nexus_common.resilience.retrying(...)`（tenacity 预设：指数退避，最多 3 次，只重试网络错误和 5xx/429）。**先超时、后重试**：所有外部 HTTP 调用经 `nexus_common.http.client(name)`，默认 connect 5s / read 60s（交易所下载 read 120s）。
- 限流：`nexus_common.resilience.rate_limit(key, rate, burst)`（Redis Lua 令牌桶）。gateway 入口按机构、用户、路由三个 key；出口限流（交易所并发 ≤ 4、DeepSeek RPM）在适配器内调用。
- 分布式锁：`nexus_common.locks.redis_lock(name, ttl)`。
- 降级：`nexus_common.degrade`：
  - `current_level(org_id) -> int`：M1 从 Redis 键 `degrade:level`（全局）和 `degrade:level:<org>` 取较大值，默认 0；M3 接 Nacos。
  - `note(level, reason)`：在当前任务上下文记录发生的降级，任务结束时写入对应记录（extraction_runs / rule_runs / flags / projects.degraded_level 取最大值）并计数指标。

### 4.7 LLM 路由

- 唯一入口：`nexus_common.llm.complete_json(purpose, messages, schema, *, data_class, org_id) -> dict`。
  - `purpose`：`extract` / `qa` / `draft` / `map_columns`。
  - `data_class` **由 complete_json 根据 `source_document_ids` 推导**（任一来源文档 org_id 非空或来源为空 → private），调用方不能声明。private 且机构未开启云端模型时只能路由到本地 vLLM，本地不可用则抛 `NexusError(LOCAL_MODEL_UNAVAILABLE)`，**不得回退到云端**；private 调用只向 Langfuse 上报元数据。
  - 路由表在 `nexus_common/llm/routes.yaml`：每个 purpose 的主模型、降级模型、切片预算（tokens）。
  - 输出用 JSON Schema 校验，失败最多修复重试 1 次（把校验错误发回模型），仍失败抛 `LLM_OUTPUT_INVALID`。
  - 每次调用自动上报 Langfuse（trace_id、purpose、模型、prompt 版本、token、成本）并经过熔断器。
- prompt 存放：`services/<svc>/src/nexus_<svc>/prompts/<purpose>/<name>.v<N>.md`，版本号写入 extraction_runs.prompt_version。
- token 计数：`nexus_common.llm.count_tokens(text, model)`；M1 用保守估算（CJK 字符 ×1.0 + 其他按 4 字符 1 token），M4 接入真实 tokenizer。
- 测试：`nexus_common.llm.testing.FakeLLM`，按 purpose 和输入哈希返回预设 JSON；所有服务测试必须用它，CI 不联网。

### 4.8 存储与加密

- `nexus_common.storage`：`put_object(bucket, key, data, sha256)`、`get_object`、`presigned_get(bucket, key, ttl)`；桶名常量：`docs-public`、`private-<org_id>`、`exports-<org_id>`、`page-images`。
- 对象键规则：公开文档 `docs-public/<source>/<sha256[:2]>/<sha256>.<ext>`；页面图像用 `storage.page_image_location()`：公开文档在 `page-images`，私有文档在 `private-<org_id>/page-images/`。私有对象的预签名 URL 最长 60 秒，签发写 audit_logs。
- `nexus_common.crypto`：`encrypt(plaintext) -> bytes`（AES-256-GCM，`NEXUS_DATA_KEY`）、`decrypt`、`hmac_hash(value) -> str`。

### 4.9 Celery

- 应用：`nexus_common.celery_app.app`（broker = RabbitMQ，backend = Redis，`task_acks_late=True`，`worker_prefetch_multiplier=1`，`task_reject_on_worker_lost=True`）。队列为 quorum 队列，`x-delivery-limit=3`（worker 被 OOM 杀掉后最多重投 3 次再进死信，避免毒消息循环），`x-consumer-timeout=3h`；每个任务的 soft/hard time limit 取自 contracts/tasks.yaml。
- 任务名、队列、参数、返回值、超时、重试次数全部以 `contracts/tasks.yaml` 为准；骨架已在各服务 `tasks.py` 里声明任务签名（函数体 `raise NotImplementedError`）。
- 每个队列配置死信交换机 `nexus.dlx`，超过重试上限的消息进入 `<queue>.dead`；`pipeline_tasks.status` 同步置为 `dead`。
- 任务开头统一调用 `nexus_common.tasks.begin(task_key, ...)`（写/更新 pipeline_tasks，重复执行时直接返回上次结果），结束调用 `finish(...)`。
- 跨任务调用：`nexus_common.tasks.run_step(name, kwargs, timeout)` / `run_steps(name, list_of_kwargs, timeout)`（send_task + 等待），**只允许在 agent 队列的 LangGraph 节点中使用**。

## 5. 主流程编排（M1）

```
gateway POST /projects/{id}/runs
  → agent POST /internal/projects/{id}/runs        （检查状态、加锁，投递 agent.run_project）
  → agent.run_project（agent 队列，执行 LangGraph，thread_id = <project_id>:<run_no>，checkpoint 存 PG）
      node ingest   → run_step("ingest.collect_project")
      node parse    → run_steps("parse.parse_document", 每个文档一个)
      node extract  → run_steps("extract.extract_document", 每个文档一个)
      node resolve  → run_step("extract.resolve_project")
      node enrich   → run_step("registry.enrich_project")
      node graph    → run_step("graph.build_project")
      node rules    → HTTP rules POST /internal/rules/run（cn_ipo）
      node review   → interrupt()   项目状态 reviewing
  ← gateway POST /projects/{id}/review:complete（reviewer）
  → agent POST /internal/projects/{id}/review:complete → 投递 agent.resume_project（Command(resume=...)）
      node finalize → 状态 done（M2 起插入 drafting 节点）
```

- 每个节点开始和结束都通过 `nexus_common.projects.transition(project_id, from, to)` 推进状态（条件更新）。
- 节点失败（review P2）：按文档的步骤（parse、extract）里单个文档失败 → 记为 issue、项目 `completeness = incomplete`，**其余文档继续**，流程照常到 reviewing；整步失败才把项目置为 `partial`。用户可以重试（成功后需再次发起运行才会纳入）或 `:skip`（接受缺失，写理由）。
- 每次发起运行 `projects.current_run_no + 1` 并插入 project_runs；采集任务每次运行都重新列文件，所以新一轮问询回复和上次失败的文件会自动补齐（review P1）。
- 取消（review P8）：`runs/current:cancel` 把 project_runs.status 置为 cancelled；每个节点开始前检查，已取消则结束；项目回到 partial。
- 复核完成的前提：hit 红旗都已 confirm/dismiss，data_insufficient 都已 acknowledge，没有 pending 候选；写一条 target_type=project 的复核记录。
- LangGraph checkpoint 在 schema `langgraph`（bootstrap 用 owner 执行 `setup()`）；agent 连接时设置 `search_path=langgraph`。
- 复核期间确认疑似同一人：gateway → agent `POST /internal/projects/{id}/rerun-rules` → 同步重跑 rules（状态 reviewing → ruling → reviewing）。

## 6. 各服务职责（M1 范围）

| 服务 | M1 必须实现 | 依赖契约 |
|---|---|---|
| gateway | `/api/v1` 全部 M1 接口；dev JWT；P1/P2；入口限流；把读请求转发到内部服务或直接读 PG（只读查询允许 gateway 直接用 repository，写操作必须走所属服务） | openapi.yaml、internal/*.yaml |
| ingest | SSE、SZSE 采集器（项目搜索、文件列表、下载、去重、入库）；BSE、HKEX 采集器在 M2/M3 | internal.yaml#/internal/ingest、tasks.yaml#ingest.* |
| parse_worker | 文本层解析降级链（MinerU → Docling → PyMuPDF）；印刷页码偏移；章节树与 kind 分类；表格；检索切片 + BM25 分词 + 向量（model-server 不可用时 embedding 留空） | tasks.yaml#parse.* |
| extract_worker | 释义表抽取；按 kind 路由章节；抽取切片（11.3）；map-reduce 合并；引用逐字校验；实体消解（12 节） | tasks.yaml#extract.*、types/facts.schema.json、types/llm/extraction.schema.json |
| registry | 工商数据链：缓存、document 层、fixture 层（企查查/AKShare 在 M2）；`/internal/registry/lookup` | internal.yaml#/internal/registry、tasks.yaml#registry.*、types/registry.schema.json |
| graph | 建图（Neo4j + PG 快照）；子图查询；路径查询；邻居查询；Neo4j 熔断时用 PG 递归 CTE（≤ 2 跳） | internal.yaml#/internal/graph、tasks.yaml#graph.* |
| rules | 规则集加载（contracts/rulesets/*.yaml + schema 校验 + 写 rule_sets）；executor 语义见 services/rules/README.md；CN-01～CN-04、CN-08～CN-11；flags upsert | internal.yaml#/internal/rules、types/ruleset.schema.json、rulesets/cn_ipo.yaml |
| agent | LangGraph 编排、interrupt/resume、重跑规则 | internal.yaml#/internal/agent、tasks.yaml#agent.* |
| model_server | `/embed`、`/rerank`（FakeBackend 用于测试） | internal.yaml#/embed、#/rerank |
| web | 见 7 节 | ts/api.d.ts |

## 7. 前端（M1）

| 路由 | 页面 |
|---|---|
| `/login` | dev 模式：粘贴 dev token（M2 换 Keycloak 跳转） |
| `/projects` | 项目列表 + 新建（搜索发行人 → 选择项目组 → 创建） |
| `/projects/:id` | 概览：状态时间线、降级等级、任务列表（失败/死信可重试）、发起运行、复核完成 |
| `/projects/:id/documents` | 文档列表；点开进入页面查看器（文本 + 页面图像，高亮引用） |
| `/projects/:id/facts` | 事实表（按类型、校验状态过滤） |
| `/projects/:id/graph` | Cytoscape 关系图；点击边看证据；弱关系虚线 |
| `/projects/:id/flags` | 红旗列表（严重度、状态）；详情含路径、证据、底稿编号、复核表单 |
| `/projects/:id/candidates` | 疑似同一人候选复核 |

前端只通过 gateway；API 客户端在 `web/src/api/client.ts`（骨架已写好，基于生成的类型）；每个页面一个目录 `web/src/pages/<name>/`，worker 只改自己的页面目录。

## 8. 测试约定（多个 worker 在同一台 Mac 上并行跑 `make ci`）

- **不写死端口、库名、临时路径**。容器一律 testcontainers（随机端口）；临时文件用 pytest `tmp_path`。
- 每次测试会话最多启动一组容器：fixture 在 `packages/nexus-common/src/nexus_common/testing/fixtures.py`（骨架提供 `pg`、`neo4j`、`redis`、`rabbitmq` session 级 fixture，`pg` 会执行全部迁移并创建 `nexus_app` 角色）。各服务 `conftest.py` 通过 `pytest_plugins = ["nexus_common.testing.fixtures"]` 引入。
- 需要容器的测试标记 `@pytest.mark.integration`；`make ci` 会运行它们（需要 Docker）。没有 Docker 时 `make ci-unit` 只跑单测，但门禁以 `make ci` 为准。
- LLM 一律 FakeLLM；外部 HTTP 一律 respx；交易所接口用录制的响应文件（`services/ingest/tests/fixtures/`）。
- 时间相关逻辑用 time-machine 冻结。
- 契约测试：gateway 用 schemathesis 对 `contracts/openapi.yaml` 跑 `services/gateway/tests/contract/`，各内部服务对 `contracts/internal.yaml` 中自己的路径同理（由各服务任务编写）。
- Pydantic 类型：对外接口用 `nexus_contracts.generated.api`；内部接口专有的类型用 `nexus_contracts.generated.internal`（其中与 api 同名的类是重复生成的副本，**一律从 api 导入**）。

## 9. 部署（本地）

- `make up PROFILE=core`：`docker compose -f deploy/compose/docker-compose.yml --profile core up -d`，然后 `make migrate`、`make seed`。
- 服务镜像：所有服务共用 `deploy/compose/python.Dockerfile`（build arg `PACKAGE`）。
- 本机进程：`make model-server`（native/model_server）；MinerU、vLLM 的启动方式写在 `docs/dev-setup.md`。

## 10. 决策补充（相对 spec 新增）

| # | 决策 | 原因 |
|---|---|---|
| A1 | 同步 FastAPI + 同步 SQLAlchemy | 驱动全同步；worker 不易写错 |
| A2 | ORM 模型集中在 nexus-common，由规划者写 | 多服务共享表，防止多份定义漂移 |
| A3 | 契约生成 Pydantic 和 TS 类型 | 字段名、类型和契约强一致 |
| A4 | LangGraph 跑在 agent 的 Celery worker，节点用 `run_step` 等待步骤任务 | 编排逻辑集中，可 checkpoint 恢复；步骤任务各自幂等 |
| A5 | M1 用 dev JWT（与 Keycloak claim 同构），M2 切 OIDC | M1 不被 Keycloak 配置拖住，切换只改 verifier |
| A6 | gateway 只读查询可直接读 PG，写操作必须走所属服务 | 减少只读接口的转发层，同时保持写入归属清晰 |
| A7 | 契约按里程碑分批定义 | M1 先能派发；后续里程碑在派发前补契约，不改已合并部分 |
| A8 | 一次性 `migrate` 服务执行 bootstrap，唯一拿到 superuser/owner 凭据 | 启动顺序可重复；业务容器最小权限（review O3、S2） |
| A9 | 日志由规划者实现并在所有入口挂载 | 日志契约和脱敏必须在第一个 worker 任务之前就生效（review O10） |
