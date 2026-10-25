# 整体审查（2026-10-26，M1）

## 结论

**T29 合并后可以进入 UAT**（不是上线：生产上线是用户的决定，M1 只在本机 docker compose 运行）。

依据：
- `make ci` 全绿：554 个 Python 测试 + 45 个前端测试，0 skip（main@T28 合并后 + 本次修复）
- 从零 `make env && make up`：一次性 migrate 成功退出，19 个常驻容器全部运行，带健康检查的 11 个全部 healthy；`scripts/demo/seed.py` 可重复运行
- 真实 API 冒烟：`/api/v1/healthz` 200、`/me` 200、`/projects` 200、无 token 401、`/openapi.json` 200、前端 5173 200
- 网关路由与 `contracts/openapi.yaml` 完全一致；内部服务路由与 `contracts/internal.yaml` 完全一致（均有回归测试）
- 第一次连真实交易所时发现采集器字段名与真实接口不符 → T29（见下）

## 问题

| # | 严重度 | 类别 | 位置 | 问题 | 处理 | 任务 |
|---|---|---|---|---|---|---|
| 1 | MAJOR | 外部接口 | `services/ingest/adapters/sse.py`、`szse.py` | 字段名、搜索参数、下载地址按合成样本写，与真实接口不符，搜索 502 | 录制真实响应，worker 重写映射 | T29 |
| 2 | MAJOR | 可运维 | `deploy/compose/docker-compose.yml` | `minio/minio` 已不在 Docker Hub 发布；自建镜像被尝试远程拉取 | 改 `pgsty/minio`、`pull_policy: never` | 已修（X15） |
| 3 | MAJOR | 可运维 | `nexus_common/bootstrap.py` | `.cypher` 注释里的分号导致初始化失败，`make up` 起不来 | 先去注释再切分 + 测试 | 已修（X15） |
| 4 | MAJOR | 契约 | `nexus_gateway/deps.py` | `/openapi.json` 500 | 显式签名 + 路由=契约测试 | 已修（X15） |
| 5 | MINOR | 契约 | gateway | 契约里的 `/api/v1/healthz` 没有实现 | 补上 | 已修 |
| 6 | MINOR | 测试 | `db/migrations` | 没有 down/up 往返测试 | 补上 | 已修 |
| 7 | MINOR | 数据 | parse_worker | 印刷页码 offset=0 时为空；重解析不清理旧行 | 已修（X11） | 已修 |
| 8 | MINOR | 代码 | graph、parse_worker | 波次期间的 NotImplementedError 降级分支 | 已删（X07） | 已修 |
| 9 | MINOR | 契约 | gateway listFacts | 第 3 波审查意见误改为 404，与 T22 AC2 冲突 | 恢复为空列表（X14） | 已修 |
| 10 | SUGGESTION | 成本 | extract | 公开文档在不同机构间重复抽取 | M2 改平台级抽取记录（X11） | 推迟 |
| 11 | SUGGESTION | 功能 | flags | `alt_paths` 固定为空 | M1 不做（X13） | 推迟 |
| 12 | SUGGESTION | 健壮性 | gateway createProject | start_run 失败后项目已建、无运行 | 可经"发起运行"恢复（X13） | 推迟 |

## 清单结果

1. **需求覆盖** — 通过。28 个任务的验收编号都能在测试里找到（脚本检查；T03/T08 的测试按行为命名，已人工核对）。不做清单里的东西没有出现。UAT 还没做。
2. **契约一致性** — 通过（修复 #4、#5 后）。网关和内部服务的路由均与契约逐条相等；错误码枚举 = 契约（X13 回归测试）；共享类型由 `make contracts` 生成，各服务复用。
3. **数据层** — 通过。RLS FORCE、角色非超级用户、派生行触发器有集成测试；并发场景（项目运行唯一、复核行锁、entity_links 唯一索引兜底、review:complete 行锁）都有测试；列表默认不截断（X10）。
4. **测试质量** — 通过。无 skip/xfail/空断言；端到端测试 `tests/e2e/test_m1_flow.py` 跑真实 ingest→parse→extract→graph→rules，只 mock 外部接口和 LLM。弱点：外部接口样本曾是合成的（#1）。
5. **跨模块一致性** — 通过。统一 `NexusError`→problem+json、loguru JSON、`nexus_common.http` 客户端、`NexusTask` 重试/失败回写。
6. **安全** — 通过。每个路由 `load_project` + `load_in_project`；四眼原则双向校验；私有文件链接 ≤60 秒且写审计；证据引文限定本项目；git 历史无密钥，`.env` 被忽略；应用启动时默认密钥直接拒绝（fail-closed）。
7. **可运维性** — 通过（修复 #2、#3 后）。从零起得来；配置全走环境变量；健康检查齐全；迁移可往返。

## 上线前（UAT 前）需要用户做的事

1. 在 `.env` 里自己填 `NEXUS_DEEPSEEK_API_KEY`（真实抽取要用）；`NEXUS_QCC_API_KEY` 可留空（注册信息链会降级）
2. 按 `planning/uat-checklist.md` 走 20 条；SSE 审核状态的数字含义（X15）请顺便核对
3. 是否需要把仓库公开（目前 private）——对外公开是你的决定
