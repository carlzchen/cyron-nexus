# M2–M4 真实数据验收报告（T94）

本报告由 `python scripts/realdata/run_m2m4.py` 对本机运行中的系统实跑生成；所有请求都经 gateway `/api/v1`，没有直接读写数据库。

| 项目 | 值 |
|---|---|
| generated_at | 2026-10-26T20:22:56+00:00 |
| started_at | 2026-10-26T20:19:44+00:00 |
| base_url | http://127.0.0.1:8000/api/v1 |
| org | demo-broker / demo-ipo |
| git_commit | b6e0661 |
| python | 3.12.14 |
| plugins | scripts/realdata/run_m2m4.py |
| run_note | 首次未绕过 vault 地址时上传返回 502 UPSTREAM_UNAVAILABLE（vault unavailable）；vault-worker 在 320m 限制下被 OOM-kill。见「运行环境与已绕过的问题」。 |
| gateway | /me 200；org=demo-broker；roles=['analyst'] |

## 运行环境与已绕过的问题

- OPA（已临时绕过）：make up 默认 core profile 不启动 OPA（deploy/compose/docker-compose.yml:324-337 的 opa 服务只在 auth/full），而 gateway 在非 test 环境默认启用 OPA（services/gateway/src/nexus_gateway/authz.py:205-212），项目级请求返回 500 INTERNAL_ERROR（detail=authorization decision unavailable）；auth profile 挂载的 deploy/compose/keycloak/opa-bundle/authz.rego 是 default-deny 占位，完整策略在 deploy/opa/policy.rego。本次用临时 OPA 容器（策略目录 deploy/opa）替换占位 bundle，未改仓库文件。
- vault 地址（已临时绕过）：gateway 容器没有 NEXUS_VAULT_URL（deploy/compose/env/common.env 未设置），Settings.vault_url 默认 http://localhost:8006（packages/nexus-common/src/nexus_common/config.py:45），上传返回 502 UPSTREAM_UNAVAILABLE（detail=vault unavailable），而 nexus-vault-1 本身 healthy。本次在 gateway 容器内临时把 127.0.0.1:8006 转发到 vault:8006 后上传返回 202，未改仓库文件。
- vault-worker 内存（已临时绕过）：320m 限制下 ForkPoolWorker 在 litellm 本地模型探测阶段被 SIGKILL（日志：Process 'ForkPoolWorker-N' exited with 'signal 9 (SIGKILL)' / WorkerLostError），upload_batches 永久停在 processing；deploy/compose/keycloak/vault.compose.yml 给 vault-worker 的 mem_limit 是 320m。本次用 docker update --memory 768m 临时提高后批次能进入 failed 终态（未改 compose 文件）。这是需要修的缺陷。
- 本机没有 vLLM（127.0.0.1:8200 不可达）也没有 model_server（127.0.0.1:8100 不可达）：私有资料抽取与未知格式流水的列映射预期降级为 LOCAL_MODEL_UNAVAILABLE。
- 前三项绕过只作用于本地容器进程，仓库文件与 compose/contracts 均未修改；下面的流程结果反映补齐 OPA、vault 地址与 worker 内存后的 M2–M4 行为。

## 汇总

| 流程 | 结果 | 步骤 | 通过 | 失败 | 阻塞 |
|---|---|---|---|---|---|
| 1 北交所项目 | 失败 | 3 | 0 | 1 | 2 |
| 2 港股项目 | 失败 | 3 | 0 | 1 | 2 |
| 3 私有资料上传与抽取 | 失败 | 17 | 13 | 3 | 1 |
| 4 底稿导出（sac_ipo） | 失败 | 4 | 0 | 1 | 3 |

合计 4 个流程、27 个步骤：通过 13、失败 6（其中外部原因 0）、阻塞 8。失败的根因汇总见文末「失败清单」。

## 流程 1：北交所项目

搜索一家真实 bse 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → 统计文档数、事实数与红旗。

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 搜索 bse 在审发行人（q=科技） | GET /issuers/search | 501 NOT_IMPLEMENTED | 200，至少 1 家 bse 发行人 | NOT_IMPLEMENTED（bse issuer search is not implemented in M1） | 9 ms |
| 2 | 建项目 | （本地） | — | 201，创建 scenario=cn_ipo 的项目 | 未执行：上一步失败，拿不到真实发行人 | 0 ms |
| 3 | 发起运行并轮询 | （本地） | — | 202，轮询到 reviewing/partial/failed | 未执行：没有项目 | 0 ms |

- 流程被上游接口阻塞，没有产生项目；根因见失败清单。

## 流程 2：港股项目

搜索一家真实 hkex 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → 统计文档数、事实数与红旗。

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 搜索 hkex 在审发行人（q=集团） | GET /issuers/search | 501 NOT_IMPLEMENTED | 200，至少 1 家 hkex 发行人 | NOT_IMPLEMENTED（hkex issuer search is not implemented in M1） | 6 ms |
| 2 | 建项目 | （本地） | — | 201，创建 scenario=hk_ipo 的项目 | 未执行：上一步失败，拿不到真实发行人 | 0 ms |
| 3 | 发起运行并轮询 | （本地） | — | 202，轮询到 reviewing/partial/failed | 未执行：没有项目 | 0 ms |

- 流程被上游接口阻塞，没有产生项目；根因见失败清单。

## 流程 3：私有资料上传与抽取

上传合成银行流水、合同 PDF、走访记录 → 等待处理 → 检查流水标准化/事实抽取/cn_private 规则 → 确认私有资料没有走云端模型（本机无 vLLM 时应降级为 LOCAL_MODEL_UNAVAILABLE）。

项目：`af23d8ad-80cb-4c82-a1b5-42250fe3624c`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 确定承载项目 | （本地） | — | 使用流程 1 的项目 | af23d8ad-80cb-4c82-a1b5-42250fe3624c（广东微容电子科技股份有限公司，回退到已有项目）（流程 1 未产出项目） | 0 ms |
| 2 | 生成合成资料 | （本地） | — | 银行流水 + 合同 PDF + 走访记录，且都带合成数据标记 | synthetic_bank_b_statement.csv(bank_statement), synthetic_contract_pv06_neg_02.pdf(contract), synthetic_visit_pv07_neg_01.docx(visit_record)（scripts/synthetic/generate.py（T35）+ 本次运行标记 dd8af4dc1ef4） | 0 ms |
| 3 | 上传 bank_statement（synthetic_bank_b_statement.csv） | POST /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads | 202 | 202，status=open 且 file_count=1 | batch=28d6a39f-4455-40d1-aa12-083ebdefd5fc status=processing files=1（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 128 ms |
| 4 | 等待 bank_statement 批次处理 | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads/28d6a39f-4455-40d1-aa12-083ebdefd5fc | 200 | imported；本机无 vLLM 时合同/走访应为 failed（local_model_unavailable），流水停在 proposed/failed | status=processing（轮询 31 次）（超时 3 分钟） | 65 ms |
| 5 | 上传 contract（synthetic_contract_pv06_neg_02.pdf） | POST /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads | 202 | 202，status=open 且 file_count=1 | batch=7a1d1fd1-b3cb-49af-9d9a-0495d5a4a0f9 status=processing files=1（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 154 ms |
| 6 | 等待 contract 批次处理 | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads/7a1d1fd1-b3cb-49af-9d9a-0495d5a4a0f9 | 200 | imported；本机无 vLLM 时合同/走访应为 failed（local_model_unavailable），流水停在 proposed/failed | status=failed（轮询 2 次） | 64 ms |
| 7 | 上传 visit_record（synthetic_visit_pv07_neg_01.docx） | POST /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads | 202 | 202，status=open 且 file_count=1 | batch=78838651-7d2c-4b1e-bc78-57486801fc9a status=processing files=1（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 132 ms |
| 8 | 等待 visit_record 批次处理 | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads/78838651-7d2c-4b1e-bc78-57486801fc9a | 200 | imported；本机无 vLLM 时合同/走访应为 failed（local_model_unavailable），流水停在 proposed/failed | status=failed（轮询 1 次） | 21 ms |
| 9 | 重复上传同一份流水（去重路径） | POST /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads | 202 | 202，同 sha256 复用 document | batch=5e4e1ecc-77a6-4e76-9d04-d60183f05783 status=processing | 62 ms |
| 10 | 读取重复上传批次的文件清单 | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads/5e4e1ecc-77a6-4e76-9d04-d60183f05783 | 200 | 200，files 至少 1 个（复用同一 document 时也必须挂到新批次） | file_count=1 files=0 status=processing | 17 ms |
| 11 | 检查合同/走访抽取的失败码（应为 LOCAL_MODEL_UNAVAILABLE） | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/tasks | 200 | 每个本次上传的合同/走访 vault_import 任务 error_code 都是 local_model_unavailable | 2 个合同/走访任务，error_code=['local_model_unavailable'] | 35 ms |
| 12 | 检查流水导入记录 | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/bank/imports | 200 | 200，出现本文件的 bank_import（proposed/imported） | status=proposed rows=0 breaks=0 | 28 ms |
| 13 | 确认列映射（POST :confirm） | POST /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/bank/imports/fac13d32-f0cb-4fe3-8da2-f34d100285d2:confirm | 200 | 200，status=imported，row_count>0 | status=imported rows=31 breaks=1 | 119 ms |
| 14 | 读取标准化流水 | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/bank/transactions?import_id=... | 200 | 200，行数与导入一致，balance_ok 可判定 | 31 行，balance_ok=false 1 行 | 40 ms |
| 15 | 检查 visit_record 事实 | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/facts?kind=visit_record | 200 | 本机无 vLLM 时抽取应失败（事实数 0），vault_import 任务 error_code=local_model_unavailable | 0 条 visit_record 事实；vault_import error_code=local_model_unavailable | 33 ms |
| 16 | 检查 cn_private 规则结果 | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest | 200 | 200，最近一次规则运行 rule_set_code=cn_private（PV-01～PV-07 覆盖率） | rule_set_code=cn_ipo | 21 ms |
| 17 | 审计私有资料未走云端模型 | （本地） | — | 任何私有资料都没有调用云端模型（失败码应为 local_model_unavailable 或流程失败） | 未执行/无法证明：批次未进入终态：bank_statement=processing | 0 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 流水行数 | 31 |
| 余额不连续行 | 1 |
| visit_record 事实数 | 0 |
| 最近规则集 | cn_ipo |
| 规则覆盖条目 | 8 |
| 项目 degraded_level | 3 |
| 本次上传任务错误码 | local_model_unavailable |

- 私有资料按 doc_type 分三个批次上传（契约要求一个批次一个 doc_type），互不影响。

## 流程 4：底稿导出（sac_ipo）

对流程 1 的项目导出 sac_ipo 底稿包 → 下载 → 校验 zip 结构与 manifest（目录编号、文件哈希）。

项目：`af23d8ad-80cb-4c82-a1b5-42250fe3624c`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 获取内置 sac_ipo 模板 | GET /templates?kind=sac_ipo | 200 | 200，至少一个 is_builtin=true、status=validated 的 sac_ipo 模板 | 0 个 sac_ipo 模板 | 11 ms |
| 2 | 复核完成（POST /review:complete） | （本地） | — | 202，写入 complete_review 记录 | 未执行：没有可用的 sac_ipo 模板 | 0 ms |
| 3 | 组装 sac_ipo 底稿包（POST /exports） | （本地） | — | 202，status=pending | 未执行：没有可用的 sac_ipo 模板 | 0 ms |
| 4 | 下载并校验 manifest | （本地） | — | zip 结构与 manifest 哈希一致 | 未执行：没有可用的 sac_ipo 模板 | 0 ms |

- 导出流程在模板前置条件处阻塞；manifest 校验逻辑由 tests/realdata/test_report.py 覆盖。

## 失败清单

### F1 1-1 搜索 bse 在审发行人（q=科技）

- **现象**：NOT_IMPLEMENTED（bse issuer search is not implemented in M1）
- **HTTP 状态与错误码**：501 NOT_IMPLEMENTED
- **相关日志**：

```
[gateway] 2026-10-26 19:55:39.678 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:58494 - "GET /api/v1/issuers/search?exchange=bse&q=%E7%A7%91%E6%8A%80&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:01:33.126 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:62808 - "GET /api/v1/issuers/search?exchange=bse&q=%E7%A7%91%E6%8A%80&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:05:17.066 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:56246 - "GET /api/v1/issuers/search?exchange=bse&q=%E7%A7%91%E6%8A%80&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:09:10.619 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:59752 - "GET /api/v1/issuers/search?exchange=bse&q=%E7%A7%91%E6%8A%80&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:12:47.496 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:62576 - "GET /api/v1/issuers/search?exchange=bse&q=%E7%A7%91%E6%8A%80&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:16:21.526 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:58986 - "GET /api/v1/issuers/search?exchange=bse&q=%E7%A7%91%E6%8A%80&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:19:45.922 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:63268 - "GET /api/v1/issuers/search?exchange=bse&q=%E7%A7%91%E6%8A%80&size=10 HTTP/1.1" 501
```
- **根因所在文件**：200 但为空：services/ingest/src/nexus_ingest/adapters/<exchange>.py 的 search 解析；501：services/gateway/src/nexus_gateway/routers/issuers.py:24-44：`M1_EXCHANGES` 只有 sse/szse，exchange=bse/hkex 直接抛 NOT_IMPLEMENTED（契约 /issuers/search 的 501 描述与之相同）

### F2 2-1 搜索 hkex 在审发行人（q=集团）

- **现象**：NOT_IMPLEMENTED（hkex issuer search is not implemented in M1）
- **HTTP 状态与错误码**：501 NOT_IMPLEMENTED
- **相关日志**：

```
[gateway] 2026-10-26 19:55:39.686 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:58494 - "GET /api/v1/issuers/search?exchange=hkex&q=%E9%9B%86%E5%9B%A2&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:01:33.134 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:62808 - "GET /api/v1/issuers/search?exchange=hkex&q=%E9%9B%86%E5%9B%A2&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:05:17.074 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:56246 - "GET /api/v1/issuers/search?exchange=hkex&q=%E9%9B%86%E5%9B%A2&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:09:10.625 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:59752 - "GET /api/v1/issuers/search?exchange=hkex&q=%E9%9B%86%E5%9B%A2&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:12:47.503 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:62576 - "GET /api/v1/issuers/search?exchange=hkex&q=%E9%9B%86%E5%9B%A2&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:16:21.534 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:58986 - "GET /api/v1/issuers/search?exchange=hkex&q=%E9%9B%86%E5%9B%A2&size=10 HTTP/1.1" 501
[gateway] 2026-10-26 20:19:45.929 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:63268 - "GET /api/v1/issuers/search?exchange=hkex&q=%E9%9B%86%E5%9B%A2&size=10 HTTP/1.1" 501
```
- **根因所在文件**：200 但为空：services/ingest/src/nexus_ingest/adapters/<exchange>.py 的 search 解析；501：services/gateway/src/nexus_gateway/routers/issuers.py:24-44：`M1_EXCHANGES` 只有 sse/szse，exchange=bse/hkex 直接抛 NOT_IMPLEMENTED（契约 /issuers/search 的 501 描述与之相同）

### F3 3-4 等待 bank_statement 批次处理

- **现象**：status=processing（轮询 31 次）
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[vault-worker] 2026-10-26 20:22:49.957 | INFO     | celery.worker.strategy:task_message_handler:161 - Task vault.import_document[ac8307f1-1230-4005-b030-2f37bf79be95] received
[vault-worker] 2026-10-26 20:22:51.335 | WARNING  | nexus_vault.service.uploads:mark_batch_failed:179 - vault: upload batch marked failed for document e2617c55-3043-41b3-80cb-d6d758682baf: NexusError: LOCAL_MODEL_UNAVAILABLE: local model failed for map_columns: UPSTREAM_UNAVAILABLE: circuit 'vllm' is open
[vault-worker] 2026-10-26 20:22:51.362 | ERROR    | celery.app.trace:_log_error:309 - Task vault.import_document[ac8307f1-1230-4005-b030-2f37bf79be95] raised unexpected: NexusError("LOCAL_MODEL_UNAVAILABLE: local model failed for map_columns: UPSTREAM_UNAVAILABLE: circuit 'vllm' is open")
Traceback (most recent call last):
  File "/app/.venv/lib/python3.12/site-packages/httpx/_transports/default.py", line 101, in map_httpcore_exceptions
    yield
  File "/app/.venv/lib/python3.12/site-packages/httpx/_transport
[vault-worker] 2026-10-26 20:22:56.209 | INFO     | celery.worker.strategy:task_message_handler:161 - Task vault.import_document[81472cd7-212a-493c-84fc-72f417e5305e] received
[vault-worker] 2026-10-26 20:22:56.227 | WARNING  | nexus_vault.service.uploads:mark_batch_failed:179 - vault: upload batch marked failed for document d71993e5-a2e2-474b-86ec-bb07921d5c64: NexusError: LOCAL_MODEL_UNAVAILABLE: local model failed for map_columns: UPSTREAM_UNAVAILABLE: circuit 'vllm' is open
[vault-worker] 2026-10-26 20:22:56.235 | ERROR    | celery.app.trace:_log_error:309 - Task vault.import_document[81472cd7-212a-493c-84fc-72f417e5305e] raised unexpected: NexusError("LOCAL_MODEL_UNAVAILABLE: local model failed for map_columns: UPSTREAM_UNAVAILABLE: circuit 'vllm' is open")
Traceback (most recent call last):
  File "/app/packages/nexus-common/src/nexus_common/resilience/__init__.py", line 205, in call_with_breaker
    return breaker(name).call(fn, *args, **kwargs)
  File "/app/.venv/lib/python3.
[vault-worker] 2026-10-26 20:22:56.295 | INFO     | celery.worker.strategy:task_message_handler:161 - Task vault.import_document[f106be20-50ee-4d0d-a737-814ef4677aa0] received
[vault-worker] 2026-10-26 20:22:56.300 | INFO     | celery.app.trace:info:128 - Task vault.import_document[f106be20-50ee-4d0d-a737-814ef4677aa0] succeeded in 0.[ID]s: {'doc_type': 'bank_statement', 'document_id': '6060cf03-3e60-42b8-a8bd-3542affe53ec', 'parse_status': 'parsed', 'bank_import_id': 'fac13d32-f0cb-4fe3-8da2-f34d100285d2', 'degraded_level': 0, 'extraction_task_id': None}
```
- **根因所在文件**：services/vault/src/nexus_vault/tasks.py:192-193：`mark_batch_imported` 在 `finish()` 之前调用，而 mark_batch_imported 统计的是 status=succeeded 的 PipelineTask（services/vault/src/nexus_vault/service/uploads.py:191-219），此刻计数仍为 0，于是批次保持 processing；之后没有任何代码再刷新它（成功的私有流水永远不到 imported）

### F4 3-10 读取重复上传批次的文件清单

- **现象**：file_count=1 files=0 status=processing
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[vault] 2026-10-26 20:22:56.293 | INFO     | nexus_vault.service.uploads:create_upload_batch:159 - vault: upload batch 5e4e1ecc-77a6-4e76-9d04-d60183f05783 registered 1 file(s)
```
- **根因所在文件**：services/vault/src/nexus_vault/service/uploads.py:76-91：`_find_existing` 按 sha256 复用已有 document，却没有把 `upload_batch_id` 改到新批次；gateway 的 `_batch_model` 按 upload_batch_id 查文件 （services/gateway/src/nexus_gateway/routers/uploads.py:101-120），因此新批次 files=[] 且该文档永远不会有导入任务，批次永久停在 processing

### F5 3-16 检查 cn_private 规则结果

- **现象**：rule_set_code=cn_ipo
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[gateway] 2026-10-26 19:58:50.127 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:59918 - "GET /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest HTTP/1.1" 200
[gateway] 2026-10-26 20:01:13.344 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:57214 - "GET /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest HTTP/1.1" 200
[gateway] 2026-10-26 20:04:43.666 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:65190 - "GET /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest HTTP/1.1" 200
[gateway] 2026-10-26 20:08:27.448 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:64466 - "GET /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest HTTP/1.1" 200
[gateway] 2026-10-26 20:12:21.188 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55824 - "GET /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest HTTP/1.1" 200
[gateway] 2026-10-26 20:15:58.019 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:62812 - "GET /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest HTTP/1.1" 200
[gateway] 2026-10-26 20:19:31.986 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55298 - "GET /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest HTTP/1.1" 200
[gateway] 2026-10-26 20:22:56.597 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:60222 - "GET /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest HTTP/1.1" 200
```
- **根因所在文件**：services/agent/src/nexus_agent/service/runs.py:41-45 `RULE_SET_BY_SCENARIO` 没有 cn_private 映射；vault 导入流水后也没有派发规则运行（services/vault/src/nexus_vault/tasks.py）

### F6 4-1 获取内置 sac_ipo 模板

- **现象**：0 个 sac_ipo 模板
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[gateway] 2026-10-26 19:54:06.192 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:64418 - "GET /api/v1/templates?kind=sac_ipo HTTP/1.1" 200
[gateway] 2026-10-26 19:58:50.182 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:59918 - "GET /api/v1/templates?kind=sac_ipo HTTP/1.1" 200
[gateway] 2026-10-26 20:04:43.727 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:65190 - "GET /api/v1/templates?kind=sac_ipo HTTP/1.1" 200
[gateway] 2026-10-26 20:08:27.501 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:64466 - "GET /api/v1/templates?kind=sac_ipo HTTP/1.1" 200
[gateway] 2026-10-26 20:12:21.249 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55824 - "GET /api/v1/templates?kind=sac_ipo HTTP/1.1" 200
[gateway] 2026-10-26 20:15:58.127 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:62812 - "GET /api/v1/templates?kind=sac_ipo HTTP/1.1" 200
[gateway] 2026-10-26 20:19:32.207 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55298 - "GET /api/v1/templates?kind=sac_ipo HTTP/1.1" 200
[gateway] 2026-10-26 20:22:56.661 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:60222 - "GET /api/v1/templates?kind=sac_ipo HTTP/1.1" 200
```
- **根因所在文件**：没有任何代码把 services/agent/src/nexus_agent/templates/ 的内置模板写入 dd_templates：`nexus_common.bootstrap` 只处理角色/迁移/规则集/Neo4j/MinIO，`GET /templates` 只读数据库（services/gateway/src/nexus_gateway/routers/templates.py:78-104）
