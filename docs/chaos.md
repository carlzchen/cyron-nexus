# 故障注入（chaos drills）

对应任务 T92 与 spec §4 SC-5（“逐个关闭依赖，核查流程 100% 完成，结果正确标注降级等级”）。这里是一组可重复执行的场景：停掉一个依赖、读公共 API 的 `project.degraded_level` / `project.completeness` / 任务状态，确认系统按 §17 的定义降级而不是静默失败，最后把依赖恢复。

相关文件：

| 文件 | 作用 |
|---|---|
| `scripts/chaos/scenarios.yaml` | 场景定义：注入命令、恢复命令、期望、超时 |
| `scripts/chaos/chaos.py` | 执行器：加载/校验场景、dry-run、轮询 API、finally 恢复、生成报告 |
| `scripts/chaos/compose/model-server-down.yml` | 把 parse-worker 的 model-server 地址指向死端口 |
| `scripts/chaos/compose/deepseek-503.yml` | 本地返回 503 的假 DeepSeek + 指向它的 extract-worker |
| `tests/chaos/test_chaos.py` | 场景完整性、dry-run、期望判定、异常时恢复的单元测试 |

## 怎么跑

### 1. 前置

```bash
make env            # 只需要一次
make up             # core profile；等 /readyz 变绿
make model-server   # 只有 model-server-down 需要（其余场景不用）
```

准备一个已经在跑的项目（`GET /api/v1/projects/<id>` 能返回），并生成 dev token：

```bash
export NEXUS_CHAOS_TOKEN="$(make dev-token ORG=<org-code> ROLES=analyst,reviewer GROUPS=<group-code> SUB=chaos)"
```

### 2. dry-run（默认）

默认就是 dry-run，只打印命令、不执行、不访问 API：

```bash
uv run python scripts/chaos/chaos.py                  # 全部场景
uv run python scripts/chaos/chaos.py --list           # 只列场景
uv run python scripts/chaos/chaos.py --scenario redis-down
```

输出是每个场景的注入命令在前、恢复命令在后，例如：

```
# neo4j-down — 停 Neo4j —— 规则改走 Postgres 边表快照，仍产出红旗（L3） (timeout 1200s, verify before restore)
docker compose --env-file .env -f deploy/compose/docker-compose.yml stop neo4j
docker compose --env-file .env -f deploy/compose/docker-compose.yml start neo4j
```

### 3. 真实执行

```bash
uv run python scripts/chaos/chaos.py --no-dry-run --project-id <project-uuid>
# 或分场景执行
uv run python scripts/chaos/chaos.py --no-dry-run --project-id <uuid> --scenario neo4j-down
```

执行器按场景顺序：

1. 打印并执行注入命令；
2. `verify_before_restore: true` 的场景在此刻开始轮询 API，直到所有期望满足或超时；
3. **无论第 2 步成功、失败还是脚本抛异常，都在 `finally` 里执行恢复命令**；
4. `verify_before_restore: false` 的场景（worker-kill）先恢复，再轮询恢复结果；
5. 全部场景结束后写 markdown 报告到 `docs/chaos-report-<YYYY-MM-DD>.md`（可用 `--report` 改路径）。报告不进 git。

需要“注入后触发一次运行”的场景（neo4j-down、minio-down、model-server-down、deepseek-503），执行器轮询期间另开终端触发：

```bash
curl -sS -X POST "http://127.0.0.1:8000/api/v1/projects/<uuid>/runs" \
  -H "Authorization: Bearer $NEXUS_CHAOS_TOKEN" -H 'Content-Type: application/json' -d '{}'
```

worker-kill 则相反：先触发运行，等 extract worker 正在处理文档时再执行场景（脚本会立刻重启 worker，然后等试恢复结果）。

### 4. 退出码

| 退出码 | 含义 |
|---|---|
| 0 | dry-run 成功，或所有场景 `passed` |
| 1 | 至少一个场景 `failed`（期望未满足）或 `error`（命令/API/恢复出错） |
| 2 | 场景文件非法、场景 id 不存在、真实运行缺 `--project-id` / token |

## 期望判定

期望用 `path` + `op` + `value` 描述，执行器把公共 API 的响应合成一个快照再逐条判断：

| 快照键 | 来源 |
|---|---|
| `project` | `GET /api/v1/projects/{id}`（含 `degraded_level`、`completeness`、`status`、`counts`） |
| `issues` | `GET /api/v1/projects/{id}/issues` |
| `tasks` | `GET /api/v1/projects/{id}/tasks` |
| `rule_run` | `GET /api/v1/projects/{id}/rule-runs/latest`（404 时为 `null`） |
| `health` | `GET /api/v1/healthz` |
| `ready` | `GET /readyz`（503 也照常解析，用来看哪个依赖断了） |

路径支持 `[*]`（收集列表字段）和 `[key=value]`（先过滤），例如 `tasks[step=extract].status`、`tasks[*].attempts`。

operator：`eq`、`ne`、`gte`、`lte`、`in`、`not_in`、`contains`、`nonempty`、`empty`、`all_in`、`any_in`、`all_eq`、`count_gte`、`count_eq`、`max_gte`。空列表不满足 `all_in` / `any_in` / `all_eq` / `max_gte`（避免“没有任务所以全部通过”的假绿）。

## 场景一览

| id | 注入 | 期望（读 API） | 超时 | spec |
|---|---|---|---|---|
| `neo4j-down` | `docker compose stop neo4j` | 规则仍 `succeeded`、`rule_run.backend=pg_snapshot`、`degraded_level>=3`、`project.status` 推进到 ruling/reviewing 之后 | 1200s | §17.2、§17.3 L3、UC-1 E3 |
| `minio-down` | `stop minio` | `completeness=incomplete`、`status∈{partial,failed}`、ingest 任务 failed/dead、`issues.failed_tasks` 非空 | 1200s | §17.4、US-02 AC2 |
| `model-server-down` | override 把 parse-worker 的 `NEXUS_MODEL_SERVER_URL` 指向死端口 | 解析任务全部 `succeeded`、`degraded_level>=1`、流程继续推进（无向量但切片入库） | 1200s | §17.3 L1、§20、§8.3 |
| `redis-down` | `stop redis` | `/readyz` 里 `redis=false`、`db=true`、`/healthz` 正常、项目与 issues 仍可读且未 failed | 300s | §17.2、§8.2、US-15 |
| `deepseek-503` | 启动 fake-deepseek（全部 503）+ 重建 extract-worker | 抽取任务 failed/dead、`error_code=upstream_unavailable`、`completeness=incomplete`、`status∈{partial,failed}` | 1200s | §17.1、§17.2、§17.3 L3/L4、§20 |
| `worker-kill` | `kill -s SIGKILL extract-worker`，立即 `start` | 抽取任务 `attempts>=2` 且全部 `succeeded`、LangGraph 走到 reviewing/done、`issues.failed_tasks` 为空 | 1200s | §17.4、UC-1 |

每条的详细期望、注入/恢复命令和现场说明写在 `scenarios.yaml` 的 `notes` 里，执行报告会原样带出。

## 与 spec §17 的对应

- §17.1 限流：DeepSeek 出口限流。503 场景验证“上游 5xx 不被当作业务错误直接放过”，最终失败被归类。
- §17.2 熔断与隔离：Neo4j、model-server、DeepSeek、Redis 各自独立；Redis 不可用时 breaker 退化为进程内状态（`nexus_common.resilience.breaker` 的 `CircuitMemoryStorage` 分支），gateway 限流失败放行（`services/gateway/src/nexus_gateway/deps.py` 的 `_take`）。
- §17.3 降级等级：L1（无向量/关 reranker）、L2（跳过企查查，本组场景不涉及）、L3（Neo4j→PG 边表、DeepSeek→本地模型）、L4（生成类暂停）。`neo4j-down` 断言 L3，`model-server-down` 断言 L1。
- §17.4 幂等与重试：`worker-kill` 验证 acks_late + `reject_on_worker_lost` 重投，`tasks.attempts` 递增且 `begin` 让成功结果幂等；RabbitMQ 重投上限与死信不在本组脚本内（需要额外制造连续失败）。

## 已知差异（脚本按 spec/实现断言，不按任务描述的括号）

1. **neo4j 的降级等级是 L3，不是 L2。** 任务条目写“降级 L2”，但 spec §17.3 把“图谱查询改用 Postgres 边表”定义为 L3，`services/rules/src/nexus_rules/adapters/graph.py:28` 的 `PG_SNAPSHOT_LEVEL` 也是 3。场景按 L3 断言，否则真实运行永远失败。
2. **MinIO 宕机不会产生 `missing_documents`。** `missing_documents` 只描述**交易所源文件下载失败**（`services/ingest/src/nexus_ingest/service/collect.py` 的 `missing_reason`），而且 gateway 当前实现（`services/gateway/src/nexus_gateway/routers/projects.py` 的 `get_project_issues`）恒返回空数组。MinIO 宕机是落库失败，表现为 ingest 任务 failed/dead、项目 partial。场景因此用 `failed_tasks` + `completeness` 判定，并在 `notes` 里说明。若实现以后补上 `missing_documents`，把该期望加回 `minio-down`。
   - 另外：`ingest` 在采集阶段就被中止时，agent 不会走到写 `completeness` 的节点；如果实测发现 `completeness` 仍是 `complete`，那是实现缺口（项目失败却没有标不完整），报告会如实标红，不要放宽断言。
3. **DeepSeek 503 不会以 Celery `TransientError` 重试。** 503 经 pybreaker → `NexusError("UPSTREAM_UNAVAILABLE")`（`packages/nexus-common/src/nexus_common/llm/__init__.py` 的 `complete_json`），Celery 只对 `TransientError` 做指数退避重试（`packages/nexus-common/src/nexus_common/celery_app.py` 的 `NexusTask.__call__`），所以任务最终是 failed/dead + `error_code=upstream_unavailable`。场景按这个可观测结果断言。
4. **model-server 不在 compose 里。** 它是宿主机原生进程（spec §8.3），无法用 `docker compose stop` 停。场景用 override 把 parse-worker 的 `NEXUS_MODEL_SERVER_URL` 指向 `127.0.0.1:9` 模拟不可达，场景声明的服务是 `parse-worker`（存在于 `docker-compose.yml`，满足“服务名都存在”的校验）。
5. **Redis 场景不制造任务失败。** Redis 只放可丢失数据（spec §8.2）；停 Redis 期间正在跑的任务可能因为 Celery 结果后端不可用而停住，恢复后继续，这属于预期，不算失败。因此期望只检查“依赖断开被看见 + API 仍可用 + 项目未 failed”。

## 安全

- 只在本地 docker compose（`core` profile）上跑；脚本只执行 `stop` / `start` / `kill` / `up --no-deps` / `rm -sf`，不删卷、不删数据。
- 恢复命令在 `finally` 里执行，脚本异常退出（包括 `Ctrl-C`）也不会把依赖留在停止状态。
- 场景文件和命令在加载时校验：非 `docker` 命令、未知服务、缺字段、未知 operator 都会拒绝执行。
- 真实运行需要显式 `--no-dry-run`；默认 dry-run 不会碰任何容器，也不会请求 API。
- 报告写到 `docs/chaos-report-<date>.md`（planning 之外），报告里只有 API 字段和命令，没有文档原文或个人数据。
