# Cyron Nexus M1 Implementation Plan

> Executed by agent-pipeline: DeepSeek workers via planning/tasks.yaml, reviewed by Claude.

**Goal:** 交付 M1：A 股（沪、深）IPO 隐性关联方核查的完整闭环——新建项目 → 采集 → 解析 → 抽取与引用校验 → 实体消解 → 工商（文档层 + fixture 层）→ 建图 → 规则 → 复核 → 完成。

**Architecture:** uv workspace 多服务（planning/architecture.md）。共享基础设施在 `nexus-common`（第 1 波先补齐），各服务只通过 `contracts/` 交互；LangGraph 编排在 agent 的 Celery worker 中；前端只调 gateway。

**Tech Stack:** Python 3.12、FastAPI（同步）、SQLAlchemy 2 + psycopg 3、Celery + RabbitMQ（quorum）+ Redis、Neo4j 5、MinIO、LiteLLM、LangGraph、PyMuPDF、Docling、React 18 + antd + TanStack Query + Cytoscape。

**Spec:** `planning/spec.md`（v1.2）、`planning/data-model.md`、`planning/architecture.md`、`planning/review-board.md`、`contracts/`。

**任务清单与验收标准**：`planning/tasks.yaml`（派发与 CI 以它为准）。本文件给出每个任务的文件、接口和必须由规划者定下的决定。

## Global Constraints

- Python `>=3.12,<3.13`；依赖只能用 `uv.lock` 已锁定的包；前端只能用 `web/package-lock.json` 已锁定的包。
- 不得修改：`contracts/`、`db/`、`planning/`、`Makefile`、`pyproject.toml`、`uv.lock`、`web/package.json`、`web/package-lock.json`、`.github/`、`conftest.py`、`packages/nexus-common/src/nexus_common/{config,errors,context,health,bootstrap,celery_app,models}.py`、`.../db/migrate.py`、`.../observability/{logging,metrics}.py`、`.../testing/`。
- 错误码只能用 `contracts/openapi.yaml#/components/schemas/ErrorCode` 中列出的；错误响应一律由 `NexusError` 产生。
- 数据库访问只能经 `nexus_common.db.session_scope` / `Repository`；不得自建 engine；机构会话 `session_scope(org_id)`，公开文档处理用 `session_scope(None)`（平台会话）。
- LLM 只能经 `nexus_common.llm.complete_json`；测试只用 `FakeLLM`；CI 不联网（外部 HTTP 用 respx）。
- 金额、比例在 JSON 中是十进制字符串，Python 中用 `Decimal`，禁止 float。
- 时间一律 UTC `datetime`（带时区）。
- 测试并行安全：不写死端口和路径，容器只用共享 fixture（`pg_urls`、`redis_url`、`rabbitmq_url`、`neo4j_conf`），需要容器的测试加 `@pytest.mark.integration`；测试目录不放 `__init__.py`。
- 日志用 `from loguru import logger`，不要 `print`；不要记录文档原文或个人信息。

## Review Focus

1. **跨机构 / 跨项目访问**：任何带 id 的接口，用其他机构或同机构其他项目组的 id 访问 → 404（*_NOT_FOUND），且不泄露存在性。由 T13 的 `load_in_project` 测试和 T21–T23 每个路由的越权用例覆盖。
2. **同名不同人**：两个发行人各有同名董事 → 只产生 `POSSIBLY_SAME_PERSON` 候选，绝不合并（T11 `test_resolution.py::test_same_name_across_issuers_not_merged`）。
3. **引用校验的规范化边界**：全角/半角括号、换行断开的句子、跨页引用 → verified；改写过的句子 → unverified（T11 `test_quotes.py` 的参数化用例）。
4. **单份文档失败**：一份 PDF 解析失败，其余文档照常抽取、项目到达 reviewing 且 completeness=incomplete（T20 `test_graph_flow.py::test_one_document_dead_does_not_block`）。
5. **重复触发**：同一项目并发两次 startRun → 只有一个运行，另一个 409 PIPELINE_RUNNING（T20 `test_runs_api.py::test_concurrent_start_one_wins`）。

---

## 波次总览

| wave | 任务 | 目标 |
|---|---|---|
| 1 | T01–T05、T07–T12 | 共享库补齐；与数据库无关的纯逻辑核心（采集适配器、解析、抽取、规则引擎）；model_server；前端外壳 |
| 2 | T06、T13–T19、T24–T27 | 任务与状态机；gateway 核心；各服务接上数据库和 Celery；前端页面（用 MSW 模拟接口） |
| 3 | T20–T23 | LangGraph 编排；gateway 业务路由 |
| 4 | T28 | 端到端演示数据与冒烟测试 |

依赖只在确实需要真实实现时才加；同波任务之间只靠接口签名（已在骨架 stub 中定好）。

---

## 第 1 波

### T01 common-db
**Files:** `packages/nexus-common/src/nexus_common/db/__init__.py`；tests `packages/nexus-common/tests/integration/test_db_session.py`、`tests/unit/test_repository_unit.py`
**Interfaces (Produces):** `session_scope(org_id: UUID | None) -> ContextManager[Session]`；`Repository[M]`：`get`、`list`、`count`、`add`、`upsert(index_elements, values, index_where=None, update_fields=None)`、`soft_delete`。签名已在 stub 中，不得改。
**Decisions:** engine 进程级单例（`sqlalchemy.create_engine(settings.database_url, pool_pre_ping=True, pool_size=5)`），`get_settings.cache_clear()` 后可重建（提供 `reset_engine()`）；`SET LOCAL app.org_id` 用 `select set_config('app.org_id', :v, true)`；`created_by/updated_by` 取 `context.actor_var`；`list/get/count` 自动 `is_deleted == 0`（模型没有该列时不加）；`upsert` 用 `sqlalchemy.dialects.postgresql.insert(...).on_conflict_do_update` 并 `RETURNING *`。

### T02 common-auth
**Files:** `packages/nexus-common/src/nexus_common/auth.py`；tests `packages/nexus-common/tests/unit/test_auth.py`
**Interfaces (Produces):** stub 中的全部函数。`principal()` 是 FastAPI 依赖（用 `fastapi.Request` 和 `Depends`），需要 DB 的部分（users upsert、org/group 解析）通过一个可注入的 `PrincipalResolver` 协议完成：`resolve(claims) -> Principal`，默认实现用 `session_scope`；测试注入假实现。
**Decisions:** dev 模式 HS256、`aud=settings.jwt_audience`、`exp` 必须存在；缺 `org_code` 或 `sub` → UNAUTHORIZED；过期 → TOKEN_EXPIRED；`X-Nexus-Principal` 为 base64url(JSON)：`{"user_id","org_id","org_code","roles","group_codes","actor"}`；service token 比较用 `hmac.compare_digest`。OIDC 模式在 M2，M1 调用时抛 `NexusError("NOT_IMPLEMENTED")`。

### T03 common-resilience
**Files:** `nexus_common/resilience/__init__.py`、`locks.py`、`degrade.py`、`http.py`（只实现 `client()`，不得改其他函数）；tests `packages/nexus-common/tests/unit/test_resilience.py`、`tests/integration/test_resilience_redis.py`
**Decisions:** 熔断用 `pybreaker.CircuitRedisStorage`（key 前缀 `breaker:`）；`rate_limit` 用一段 Lua 令牌桶脚本（key `rl:<key>`，存 tokens 与时间戳）；`redis_lock` 用 `SET NX PX` + 校验 token 的 Lua 释放；`degrade.note` 用 contextvar 累积 `[(level, component, reason)]`，`noted_level()` 取最大；`client()` 返回 `httpx.Client(timeout=httpx.Timeout(connect=5, read=...))`，事件钩子把 5xx/429/连接错误转成 `TransientError`，内部服务名（gateway/ingest/…）自动加服务令牌与 `X-Request-ID`。

### T04 common-storage
**Files:** `nexus_common/storage.py`、`crypto.py`；tests `tests/unit/test_crypto.py`、`tests/integration/test_storage_minio.py`（MinIO 用 `testcontainers.minio`）
**Decisions:** 桶不存在时创建，"已存在"异常视为成功；`private-*` 桶上传带 SSE-S3 头（MinIO 未配置 KMS 时抛明确错误）；`presigned_get` 对 `private-*` 桶把 ttl 截到 60 秒；AES-GCM 用 `cryptography.hazmat.primitives.ciphers.aead.AESGCM`，nonce 12 字节随机；`hmac_hash` 先折叠空白再 HMAC。

### T05 common-llm
**Files:** `nexus_common/llm/__init__.py`、`llm/testing.py`；tests `tests/unit/test_llm.py`
**Decisions:** 路由读 `llm/routes.yaml`；LiteLLM 调用 `litellm.completion(model=..., messages=..., response_format={"type":"json_object"}, api_base=..., api_key=...)`；data_class 推导：`source_document_ids` 为空或查到任一 `documents.org_id IS NOT NULL` → private（查询经可注入的 `DocumentOrgLookup`，测试替换）；private 时 Langfuse 只传元数据；校验失败把 `jsonschema` 错误信息作为一条 user 消息追加后重试一次；`count_tokens` 按 CJK 1 字 1 token，其余 4 字符 1 token 向上取整。

### T07 model-server
**Files:** `native/model_server/src/nexus_model_server/`（backend.py、routers/）；tests `native/model_server/tests/unit/`
**Decisions:** `NEXUS_MODEL_FAKE=true` 用 FakeBackend（向量 = sha256 扩展到 1024 维后 L2 归一化；rerank 分数 = 字符重叠率）；真实后端懒加载 `FlagEmbedding.BGEM3FlagModel(~/models/bge-m3, use_fp16=True, devices="mps")`、`FlagReranker(~/models/bge-reranker-v2-m3)`；`/readyz` 在模型加载完成前返回 503；需要服务令牌（`nexus_common.auth` 中的 header 名）。

### T08 web-shell
**Files:** `web/src/App.tsx`、`web/src/components/`、`web/src/pages/login/`、`web/src/api/hooks/`、`web/src/test/msw/`、`web/src/test/setup.ts`
**Produces（页面任务必须使用）:** `<AppLayout>`（顶栏 + 项目侧边导航）、`<RequireAuth>`、`<ProblemAlert error>`（展示 problem+json 的 code/detail/trace_id）、`<DegradeBadge level reasons>`、`<StatusTag status>`、`useMe()`；MSW `handlers` 注册点 `web/src/test/msw/handlers.ts`（导出数组，页面任务在自己目录下的 `*.msw.ts` 定义 handler，在自己的测试里 `server.use(...)`，不改共享文件）。
**Decisions:** dev 登录页：粘贴 token → `auth.set` → 跳转 `/projects`；所有业务路由包在 `RequireAuth` + `AppLayout` 内。

### T09 ingest-adapters
**Files:** `services/ingest/src/nexus_ingest/adapters/`（`base.py`、`sse.py`、`szse.py`）、`services/ingest/tests/unit/test_adapters_*.py`、`services/ingest/tests/fixtures/`
**Produces:** `class Collector(Protocol)`: `search(q: str, page: int, size: int) -> IssuerCandidatePage`、`get_issuer(external_ref: str) -> IssuerCandidate`、`list_files(external_ref: str) -> list[RemoteFile]`、`download(f: RemoteFile) -> bytes`；`RemoteFile(title, url, doc_type, published_at, inquiry_round)`（dataclass）；`get_collector(exchange) -> Collector`（bse/hkex → `NexusError("NOT_IMPLEMENTED")`）。
**Decisions:** 接口与参数照 spec 10.1（SSE `SH_XM_LB`、`GP_COMMON_FILE_SEARCH` + Referer；SZSE `projectrends/query|details` + Referer + X-Requested-With，`enquiryResponseAttachment` 为问询回复）；文件类型映射 I0011→prospectus_filing、I0012→prospectus_hearing、I0013→prospectus_registration；HTTP 用构造参数注入的 `httpx.Client`（生产传 `nexus_common.http.client("sse")`）；测试用 respx + `tests/fixtures/<exchange>/*.json` 录制响应（worker 根据接口结构手写合理样本，标注"合成样本"）。

### T10 parse-core
**Files:** `services/parse_worker/src/nexus_parse_worker/service/`（`parsers.py`、`sections.py`、`chunking.py`、`pageno.py`）；tests `services/parse_worker/tests/unit/`、`tests/fixtures/`（用 PyMuPDF 在测试中生成 PDF，不提交大文件）
**Produces:** `parse_pdf(data: bytes) -> ParsedDoc`（`pages: list[ParsedPage(page_no, text, tables, parser, status)]`、`outline`）；`build_sections(parsed) -> list[SectionNode(ordinal, level, title, path, kind, start_page, end_page, parent_ordinal)]`；`printed_page_offset(parsed) -> int`；`make_retrieval_chunks(parsed, sections) -> list[ChunkSpec(ordinal, section_ordinal, page_start, page_end, is_table, text, token_count, bm25_tokens)]`。
**Decisions:** 降级链 MinerU（HTTP `settings.mineru_url`，熔断器 `mineru`）→ Docling → PyMuPDF，逐页记录 parser；无文本层页（字符 < 20 且有图像）M1 标 `needs_manual`；章节 kind 按标题关键词表（释义→definitions；股本/股东→shareholders；董事、监事、高级管理人员→officers；关联方/关联交易→related_parties/related_transactions；主要客户/供应商→customers_suppliers；问询问题标题 `问题\d+`→inquiry_question）；检索切片 ≈500 tokens（`nexus_common.llm.count_tokens`），表格不切断，超长表按行切并重复表头。

### T11 extract-core
**Files:** `services/extract_worker/src/nexus_extract_worker/service/`（`planning.py`、`merge.py`、`quotes.py`、`resolution.py`、`normalize.py`）；tests `services/extract_worker/tests/unit/`
**Produces:** `plan_extraction_chunks(sections, pages, tables, kind, budget) -> list[ExtractChunk]`；`merge_facts(raw: list[RawFact]) -> list[MergedFact]`（同 merge_key 合并、冲突标记）；`verify_quote(quote, pages: dict[int,str], page_start, page_end, ocr: bool) -> (status, similarity)`；`normalize_amount(text, unit_text) -> Decimal`、`normalize_ratio(text) -> Decimal | None`；`resolve_entities(facts, aliases, existing) -> ResolutionResult(entities, aliases, candidates, links)`。
**Decisions:** 规范化：NFKC、去所有空白、统一引号；跨页：拼接 `page_start` 与 `page_end` 文本；fuzzy 只对 OCR 页启用（`rapidfuzz.fuzz.partial_ratio ≥ 90`）；公司只按 uscc/hk_cr_no/lei 合并，人员只在同一 `person_scope_key` 内按姓名合并，跨发行人同名 → 候选（evidence reasons 取自 spec 12）。

### T12 rules-core
**Files:** `services/rules/src/nexus_rules/service/`（`loader.py`、`sets.py`、`executors.py`、`engine.py`）；tests `services/rules/tests/unit/`
**Produces:** `load_ruleset(definition_yaml: str) -> RuleSet`；`class GraphPort(Protocol)`: `find_paths(PathQuery) -> PathQueryResult`、`neighbors(NeighborQuery) -> NeighborResult`；`class FactsPort(Protocol)`: `facts(kind) -> list[FactView]`、`issuer_entity_id() -> UUID`；`run_ruleset(rs, facts: FactsPort, graph: GraphPort, thresholds) -> EngineResult(hits: list[Hit], insufficient: list[Insufficient], coverage: list[RuleCoverage])`（类型用 `nexus_contracts.generated.internal/api`）。
**Decisions:** 语义全部按 `services/rules/README.md`；执行顺序 = YAML 顺序（`exclude_if_hit_by` 依赖它）；Decimal 比较；纯函数，无 IO。

---

## 第 2 波

### T06 common-tasks（依赖 T01）
**Files:** `nexus_common/tasks.py`、`projects.py`；tests `packages/nexus-common/tests/integration/test_tasks_projects.py`、`tests/unit/test_task_key.py`
**Decisions:** `begin` 用 `pipeline_tasks` upsert（`ON CONFLICT (task_key) WHERE is_deleted = 0`），已 succeeded 返回 `result`；`run_step` 用 `app.send_task(name, kwargs=..., queue=TASK_NAMES[name])` + `AsyncResult.get(timeout, disable_sync_subtasks=False)`；`transition` 用 `ALLOWED` 校验后条件更新并写 `project_status_history`。

### T13 gateway-core（依赖 T01、T02）
**Files:** `services/gateway/src/nexus_gateway/{authz.py,clients.py,deps.py}`、`routers/me.py`；tests `services/gateway/tests/unit/test_authz.py`、`tests/integration/test_me_users.py`
**Produces:** `authorize(principal, action, project)`；`deps.load_project(project_id, principal, action) -> Project`；`deps.load_in_project(project, kind: Literal["document","flag","candidate","task","edge","entity"], id) -> row`；`clients.Internal`（`ingest`、`registry`、`graph`、`rules`、`agent` 各一个方法组，签名与 `contracts/internal.yaml` 的 operationId 同名蛇形，例如 `graph.project_subgraph(project_id, depth, include_weak) -> Subgraph`）；入口限流依赖 `rate_limited()`。实现 `GET /me`、`GET /org/users`。
**Decisions:** authz 规则：P1；analyst 需项目组成员；名单内 reviewer 可跨组；`restricted` 项目 M1 不存在（创建即 501）。X-Request-ID 不符合 `^[0-9a-f]{32}$` 时重新生成。

### T14 ingest-service（依赖 T01、T03、T04、T09）
**Files:** `services/ingest/src/nexus_ingest/{tasks.py,routers/issuers.py,service/,repo/}`；tests `services/ingest/tests/integration/`
**Decisions:** 实现 `ingest.collect_project` 与两个内部接口；文档入库用平台会话，`project_documents` 用机构会话；同 sha256 复用；`missing` 按 contracts/tasks.yaml。

### T15 parse-service（依赖 T01、T04、T10）
**Files:** `services/parse_worker/src/nexus_parse_worker/{tasks.py,repo/}`；tests `services/parse_worker/tests/integration/`
**Decisions:** 已 parsed 的公开文档直接返回统计；页面图像按 `storage.page_image_location` 写入；embedding 调 model_server（熔断 `model_server`，失败则 embedding 为 NULL 并 `degrade.note(1, ...)`）。

### T16 extract-service（依赖 T01、T05、T11）
**Files:** `services/extract_worker/src/nexus_extract_worker/{tasks.py,repo/,prompts/}`；tests `services/extract_worker/tests/integration/`
**Decisions:** prompt 文件 `prompts/extract/<kind>.v1.md`（每个 M1 事实类型一个）；`resolve_project` 写 entities/aliases/candidates 并回填 `projects.issuer_entity_id`；公开文档事实用平台会话写。

### T17 registry-service（依赖 T01）
**Files:** `services/registry/src/nexus_registry/`（tasks、routers/lookup.py、service/、providers/）；tests `services/registry/tests/`
**Decisions:** 数据链顺序与 skipped 原因按契约；M1 只实现 cache、document（从 facts 和 inquiry_verification 生成 basic/shareholder/officer）、fixture（`providers/fixtures/*.json`，只在 `NEXUS_ENV in {dev,test}` 启用）；qcc_mcp/akshare/gleif 返回 skipped(not_implemented)；私有实体跳过外部层（private_entity）。

### T18 graph-service（依赖 T01、T03）
**Files:** `services/graph/src/nexus_graph/`（tasks、routers/*、service/、repo/、neo4j_store.py、pg_store.py）；tests `services/graph/tests/`
**Decisions:** 一个 `GraphStore` 协议两种实现（Neo4j、PG 递归 CTE ≤2 跳），按熔断器 `neo4j` 切换并 `degrade.note(3,...)`；Neo4j 关系统一类型 `REL` + 属性 `type`（与 `db/neo4j/0001_constraints.cypher` 的 `REL` 约束一致）；edge_key = sha256(`<org_id 或 public>|src|dst|rel_type|discriminator`)；所有查询加机构过滤；路径/邻居接口校验实体属于项目子图。

### T19 rules-service（依赖 T01、T12）
**Files:** `services/rules/src/nexus_rules/`（routers/*、adapters/、repo/）；tests `services/rules/tests/`
**Decisions:** `GraphPort` 实现走 graph 内部 HTTP（`nexus_common.http.client("graph")`）；`FactsPort` 读 PG；flags upsert 与 retire 规则按 data-model.md#flags；写 `rule_runs.coverage`。

### T24–T27 web pages（依赖 T08）
| 任务 | 目录 | 页面 |
|---|---|---|
| T24 | `web/src/pages/projects/`、`web/src/pages/project-overview/` | 列表、新建（搜索发行人、选项目组）、概览（状态时间线、进度、issues、任务重试/跳过、发起/取消运行、成员管理、复核完成） |
| T25 | `web/src/pages/documents/`、`web/src/pages/facts/` | 文档列表、页面查看器（文本 + 图像 + 引用高亮）、事实表 |
| T26 | `web/src/pages/graph/` | Cytoscape 图（弱关系虚线、点击边看证据） |
| T27 | `web/src/pages/flags/`、`web/src/pages/candidates/` | 红旗列表（hit 与 data_insufficient 分组；空列表展示覆盖率）、详情（路径文字链、证据、复核表单含 dismiss_category、批量 acknowledge）、候选复核 |
**Decisions:** 只用 `@/api/client` 与 T08 组件；每页测试用 MSW。

---

## 第 3 波

### T20 agent（依赖 T06）
**Files:** `services/agent/src/nexus_agent/`（`graph_flow.py`、`tasks.py`、`routers/runs.py`、`service/`）；tests `services/agent/tests/`
**Decisions:** LangGraph 状态 `{project_id, org_id, run_no, document_ids, issues, degrade}`；节点顺序 architecture.md §5；checkpointer `PostgresSaver`（search_path=langgraph）；节点内用 `run_step(s)`，测试用 monkeypatch 替换为假实现；`startRun` 插入 project_runs（部分唯一索引兜底并发）；review 节点 `interrupt()`，resume 前校验复核完成前提；cancel 检查。

### T21 gateway-projects（依赖 T13）
`routers/projects.py`：projects CRUD（含自动发起运行、501 restricted）、runs、cancel、review:complete（转发 agent）、members、history、tasks（retry、skip）、issues。

### T22 gateway-read（依赖 T13）
`routers/documents.py`、`routers/facts.py`、`routers/graph.py`：文档、页面、文件预签名（私有 60s + 审计）、事实、子图、边证据、跨公司穿透（501）。

### T23 gateway-review（依赖 T13）
`routers/flags.py`、`routers/candidates.py`：红旗列表/详情（路径补 EntityRef、alt_paths）、复核（角色规则、dismiss_category、RULES_RERUNNING）、rule-runs/latest、候选复核（confirm 后同步调用 agent rerun-rules）。

## 第 4 波

### T28 demo-e2e（依赖 T14–T23）
**Files:** `scripts/demo/`、`tests/e2e/`
**Decisions:** 用 PyMuPDF 合成一份含释义、股东、董监高、前五大客户供应商章节的"演示招股书"和一份问询回复，植入 CN-01、CN-04、CN-09 可命中的关系；e2e 测试在容器里用 FakeLLM 跑完整流程到 reviewing，断言红旗与覆盖率。
