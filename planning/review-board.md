# 评审委员会记录（第 1 轮，2026-10-25）

## 结论

**可以进入任务拆分。** 共 49 条意见（产品 15、安全 15、运维 13，另有主席按架构、DBA、测试、并行交付视角自审 6 条）。
BLOCKER 8 条全部接受并修改；MAJOR 全部接受（部分只在 M1 做最小版本，余下进 M2，见"推迟项"）。修改后 `make ci` 全绿（23 个 Python 测试，含 5 个新增的 schema 安全集成测试）。

**过程说明**：原计划 7 个独立子 agent 评审。产品、安全、运维 3 位完成；架构、DBA、测试、并行交付 4 位因会话额度用尽中途失败。按用户要求不再重开 agent，由主席按这 4 个角色自审（独立性不如原方案，已在此说明）。

**关于修改 0001 迁移**：规则是"不修改已合并的迁移"。0001 只在本地提交、从未推送或派发，因此本轮直接修改 0001；从推送到 GitHub 起严格只新增迁移。

## 意见汇总

| # | 严重度 | 角色 | 标题 | 裁决 | 处理 |
|---|---|---|---|---|---|
| 1 | BLOCKER | 安全+运维 | 容器读不到 `.env`，全部服务用公开默认密钥，可伪造 JWT | 接受 | compose env_file + `--env-file .env` 插值；Settings fail-closed 校验；`make env` 生成随机密钥；.dockerignore 排除 .env |
| 2 | BLOCKER | 安全+运维 | superuser owner 连接串下发到每个容器，RLS 可被绕过 | 接受 | 角色改为 postgres(superuser) → nexus_owner(非 superuser) → nexus_app；只有一次性 migrate 服务拿 superuser/owner；全部 RLS 表 FORCE |
| 3 | BLOCKER | 安全 | "公开+本机构"表的写策略允许任意机构改写公开行、私有派生写成公开 | 接受 | 读写分离 policy（写：org_id IS NOT DISTINCT FROM app_org_id()）；派生表/边/候选/工商事实的 org 一致性触发器；公开文档处理统一在平台会话 |
| 4 | BLOCKER | 运维 | 内存超 VM 上限，OOM + reject_on_worker_lost 形成毒消息循环 | 接受 | 全部 mem_limit；parse -c1 + max-memory-per-child；agent/extract/registry 用 threads；quorum 队列 x-delivery-limit=3；内存预算写进 dev-setup |
| 5 | BLOCKER | 产品 | 缺失文件补不回、新一轮问询采不到 | 接受 | ingest task_key 含 run_no，每次运行重新列文件；GET /projects/{id}/issues 暴露 missing |
| 6 | BLOCKER | 产品 | partial 一义两用，一份文档失败整个项目卡死 | 接受 | 新增 completeness；按文档失败不中断；`tasks/{id}:skip`；整步失败才 partial |
| 7 | BLOCKER | 产品 | "未发现"和"查不了"分不出 | 接受 | 规则 per_target_data_check + coverage；GET /projects/{id}/rule-runs/latest；前端空列表必须展示覆盖率 |
| 8 | BLOCKER | 主席（DBA） | pipeline_tasks 没地方存结果，begin() 的幂等返回无法实现；没有运行记录表 | 接受 | pipeline_tasks 加 result、run_no、document_id、error_code；新增 project_runs |
| 9 | MAJOR | 产品 | 复核人无法选择、可自审 | 接受 | GET /org/users、DELETE members；SELF_REVIEW_FORBIDDEN；名单内 reviewer 可跨组访问 |
| 10 | MAJOR | 产品 | requires 语义造成假"数据不足"，data_insufficient 难懂且可被忽略 | 接受 | requires_all / requires_any / allow_empty；data_insufficient 固定 info、带 missing_requirements；复核完成前必须 acknowledge |
| 11 | MAJOR | 产品 | 候选不拦复核完成；SAME_PERSON 强弱未定义；重跑期间无提示 | 接受 | PENDING_CANDIDATES_REMAIN；SAME_* 为强关系；RULES_RERUNNING；确认候选返回红旗变化 |
| 12 | MAJOR | 产品 | 红旗路径读不懂 | 接受 | PathStep 加 src_ref/dst_ref/props；EvidenceItem 加 provider/queried_at；alt_paths、paths_count |
| 13 | MAJOR | 产品 | 不能取消运行、删除项目，failed 无法恢复 | 接受 | runs/current:cancel；DELETE /projects/{id}（有复核记录不能删）；startRun 接受 failed |
| 14 | MAJOR | 产品 | 失败和降级原因看不懂 | 接受 | PipelineTask 加 document、error_code；issues 接口含 degrade_reasons；counts 加进度 |
| 15 | MAJOR | 产品 | M1 静默接受 restricted 但不隔离 | 接受 | M1 对 restricted 返回 501 NOT_IMPLEMENTED |
| 16 | MAJOR | 产品 | 规则重叠导致重复复核；CN-10 噪声；小股东扩散 | 接受 | exclude_if_hit_by；CN-10 只看交易对手；shareholder_min_ratio=5% |
| 17 | MAJOR | 安全 | 跨机构全局唯一索引造成存在性探测和 DoS | 接受 | entities 唯一键按可见域；edge_key 含 org |
| 18 | MAJOR | 安全 | 服务间信任只靠共享 token + 未签名 Principal | 部分接受 | M1：内部服务必须校验 project/org/子图归属，model_server 也要令牌并只监听 127.0.0.1，web 不在 backend 网络；签名 Principal JWT 推迟到 M2 |
| 19 | MAJOR | 安全 | 子资源 ID 未绑定项目（IDOR） | 接受 | 契约总则写明子资源归属规则；gateway `load_in_project` |
| 20 | MAJOR | 安全 | 409 泄露隔离墙后的项目 id；跨公司穿透泄露 project_id | 接受 | existing_project_id 只对有权者返回；跨公司穿透的可见性规则在 M2 契约中定义 |
| 21 | MAJOR | 安全 | LLM data_class 由调用方声明；Langfuse 收私有原文；M3 没有本地模型 | 接受 | data_class 从 source_document_ids 推导；private 只报元数据；M3 先部署底座模型 |
| 22 | MAJOR | 安全 | 私有实体发给第三方、工商结果无隔离 | 接受 | registry_facts 加 org_id + RLS；私有实体默认不查外部 provider（private_entity） |
| 23 | MAJOR | 安全 | 私有页面图像在共享桶；预签名缺管控 | 部分接受 | 私有页面图像进 private-<org>；私有预签名 ≤60s 且审计；MinIO KMS；按服务的 MinIO 用户推迟 M2 |
| 24 | MAJOR | 安全+运维 | 端口全绑 0.0.0.0、默认口令、Redis 无密码 | 接受 | 全部 127.0.0.1；口令全部来自 .env；Redis requirepass |
| 25 | MAJOR | 运维 | 首次启动无编排、make seed 不存在 | 接受 | 一次性 migrate 服务 + `make bootstrap`；删除 seed 说法 |
| 26 | MAJOR | 运维 | 健康检查和重启策略缺失，/readyz 无检查项 | 接受 | infra 全部 healthcheck + restart；depends_on service_healthy；standard_checks()（db、redis、broker） |
| 27 | MAJOR | 运维 | Celery 长任务与 consumer_timeout、agent 槽位冲突 | 接受 | agent_run / agent_control 两个队列；x-consumer-timeout=3h；time limit 取自契约 |
| 28 | MAJOR | 运维 | 镜像每次改代码都全量重装；Docling 模型不持久 | 接受 | 两阶段构建 + uv cache mount；同包服务共用镜像；hf-cache 卷；非 root |
| 29 | MAJOR | 运维 | Langfuse 起不来或收不到数据 | 接受 | bootstrap 建 langfuse 库/角色、MinIO 桶；Redis db 1；LANGFUSE_INIT_*；Makefile 多 profile |
| 30 | MAJOR | 运维 | LangGraph schema 无权限 | 接受 | 0001 建 schema langgraph 和默认授权；bootstrap 用 owner 执行 setup() |
| 31 | MAJOR | 运维 | Neo4j 无初始化 | 接受 | db/neo4j/0001_constraints.cypher，由 bootstrap 执行 |
| 32 | MAJOR | 运维 | 日志从未挂载；PII 落盘；日志不轮转 | 接受 | 规划者实现 setup_logging（含脱敏），create_service_app 和 Celery 信号调用；json-file 轮转 |
| 33 | MAJOR | 主席（DBA） | rule_sets 由应用写入，和"应用只读全局配置"矛盾 | 接受 | 规则集由 bootstrap 加载，nexus_app 只读 |
| 34 | MAJOR | 主席（并行交付） | gateway 的 authz.py、clients.py 和 web 公共布局会被多个任务修改 | 接受 | 任务拆分时：gateway-core（authz、clients、依赖）放在 gateway 路由任务之前的波次；web-shell（布局、导航、公共组件）放在页面任务之前 |
| 35 | MINOR | 产品 | CN-03 口径、CN-02 范围、CN-11 文案、info 可批量知悉 | 接受 | 规则集已修订；spec 同步 CN-02 口径；批量 acknowledge 由前端完成 |
| 36 | MINOR | 产品 | 分析师不能留言、驳回无分类、复核完成无签字记录 | 部分接受 | 分析师可 comment；dismiss_category；complete_review 记录。事实级复核推迟 M2 |
| 37 | MINOR | 产品 | 新建项目要再点一次运行；必须先选交易所 | 接受 | 新建后自动发起运行；exchange 可选；bse/hkex 返回 501 |
| 38 | MINOR | 安全 | nexus_app 授权过宽；migrate 拼接 SQL | 接受 | 按表最小授权；sql.Literal |
| 39 | MINOR | 安全 | addProjectMember 权限过宽 | 接受 | reviewer 必须有角色且不能自审；restricted 项目在 M1 不可用 |
| 40 | MINOR | 安全 | external_ref、X-Request-ID 无格式校验 | 部分接受 | external_ref 加 pattern；X-Request-ID 校验交给 gateway-core 任务（不符合 32 位 hex 就重新生成） |
| 41 | MINOR | 安全 | last_error 原样展示、/metrics 对外 | 接受 | last_error 只放脱敏摘要；端口只绑 127.0.0.1 |
| 42 | MINOR | 运维 | 私有桶 SSE 需要 KMS；桶创建竞态；镜像浮动标签 | 部分接受 | 配 MINIO_KMS_SECRET_KEY；"桶已存在"视为成功写进 storage 任务；主要镜像已固定小版本，minio 仍是 latest（推迟） |
| 43 | MINOR | 运维 | web 每次 npm ci；文档写的 nginx 8080 不对 | 接受 | 命名卷 + lock 比较；文档已改 |
| 44 | SUGGESTION | 产品 | 证据跳转原文页、bbox 高亮 | 接受 | Quote.bboxes（可选）；file?page= |
| 45 | SUGGESTION | 运维 | model_server 预热和就绪探测 | 接受 | 交给 model-server 任务：启动预热、/readyz |
| 46 | — | 主席（测试） | session fixture 通过 os.environ 和 lru_cache 传递配置 | 驳回 | 每个 worktree 是独立进程，环境变量不跨进程泄漏；fixture 已 cache_clear |
| 47 | — | 主席（架构） | internal.py 中与 api.py 重复生成的模型可能混用 | 接受（文档） | architecture.md 规定一律从 api 导入共享类型 |
| 48 | — | 主席（测试） | pg fixture 原来用 superuser，测不出 RLS | 接受 | fixture 改为 superuser bootstrap → 非 superuser owner；新增 5 个安全集成测试 |
| 49 | — | 主席（DBA） | bootstrap 重跑时 ALTER ROLE NOSUPERUSER 需要 superuser | 接受（已修） | 重跑只改密码；已实测 bootstrap 两次、迁移 up→down→up |

## 推迟项（写进 M2 契约，不影响 M1 派发）

1. 服务间签名 Principal（短时 JWT）与按服务的凭据、MinIO 按服务用户。
2. 跨公司穿透（US-09）的可见性规则：不可见项目只返回"存在其他命中"。
3. 事实级复核（标记抽取错误）。
4. minio 镜像固定版本。

## 本轮修改的文件

- `db/migrations/0001_init.up.sql` / `.down.sql`：project_runs；projects.completeness、current_run_no；pipeline_tasks 新列与状态；rule_runs.coverage；flags.missing_requirements；reviews 新取值与 dismiss_category；registry_facts.org_id；按可见域的唯一索引；读写分离 RLS + FORCE；一致性触发器；langgraph schema；最小授权
- `db/neo4j/0001_constraints.cypher`（新增）
- `contracts/openapi.yaml`、`contracts/internal.yaml`、`contracts/tasks.yaml`、`contracts/types/ruleset.schema.json`、`contracts/types/facts.schema.json`、`contracts/rulesets/cn_ipo.yaml`，以及重新生成的 Pydantic / TS 类型
- `packages/nexus-common`：config（fail-closed、bootstrap 凭据）、db/migrate、bootstrap（新增）、health（新增）、observability/logging（实现）、celery_app（quorum、两个 agent 队列、time limit）、llm（data_class 推导）、storage（私有页面图像）、http（挂载日志）、models（重新生成）、testing/fixtures
- `services/*/src/*/app.py`（就绪检查）、`services/*/src/*/tasks.py`（run_no）、`services/rules/README.md`
- `deploy/compose/*`、`.dockerignore`、`.env.example`、`Makefile`、`scripts/gen_env.py`（新增）
- `planning/spec.md`（v1.2）、`planning/architecture.md`、`planning/data-model.md`、`docs/dev-setup.md`
