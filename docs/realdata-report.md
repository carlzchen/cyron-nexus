# M2–M4 真实数据验收报告（T94）

本报告由 `python scripts/realdata/run_m2m4.py` 对本机运行中的系统实跑生成；所有请求都经 gateway `/api/v1`，没有直接读写数据库。

| 项目 | 值 |
|---|---|
| generated_at | 2026-10-26T21:36:25+00:00 |
| started_at | 2026-10-26T21:36:05+00:00 |
| base_url | http://127.0.0.1:8000/api/v1 |
| org | demo-broker / demo-ipo |
| git_commit | e91c33a |
| python | 3.12.14 |
| plugins | scripts/realdata/run_m2m4.py |
| gateway | /me 200；org=demo-broker；roles=['analyst'] |

## 汇总

| 流程 | 结果 | 步骤 | 通过 | 失败 | 阻塞 |
|---|---|---|---|---|---|
| 1 北交所项目 | 失败 | 4 | 2 | 1 | 1 |
| 2 港股项目 | 失败 | 4 | 2 | 1 | 1 |
| 3 私有资料上传与抽取 | 失败 | 8 | 2 | 5 | 1 |
| 4 底稿导出（sac_ipo） | 失败 | 3 | 1 | 1 | 1 |

合计 4 个流程、19 个步骤：通过 7、失败 8（其中外部原因 0）、阻塞 4。失败的根因汇总见文末「失败清单」。

## 流程 1：北交所项目

搜索一家真实 bse 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → 统计文档数、事实数与红旗。

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 搜索 bse 在审发行人（q=科技） | GET /issuers/search | 200 | 200，至少 1 家 bse 发行人 | 200，返回 10 家 | 1429 ms |
| 2 | 选定发行人 | （本地） | — | 一家真实 bse 在审发行人 | 北京颖泰嘉和生物科技股份有限公司（GF2020040002，终止） | 0 ms |
| 3 | 建项目 | POST /projects | 501 NOT_IMPLEMENTED | 201，自动发起第 1 次运行 | NOT_IMPLEMENTED（bse projects are not implemented in M1） | 23 ms |
| 4 | 发起运行并轮询 | （本地） | — | 202，轮询到 reviewing/partial/failed | 未执行：没有项目 | 0 ms |

## 流程 2：港股项目

搜索一家真实 hkex 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → 统计文档数、事实数与红旗。

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 搜索 hkex 在审发行人（q=集团） | GET /issuers/search | 200 | 200，至少 1 家 hkex 发行人 | 200，返回 1 家 | 4167 ms |
| 2 | 选定发行人 | （本地） | — | 一家真实 hkex 在审发行人 | 清陶(昆山)能源发展集团股份有限公司（108429，申請版本（第一次呈交）－全文檔案－多檔案） | 0 ms |
| 3 | 建项目 | POST /projects | 501 NOT_IMPLEMENTED | 201，自动发起第 1 次运行 | NOT_IMPLEMENTED（hkex projects are not implemented in M1） | 11 ms |
| 4 | 发起运行并轮询 | （本地） | — | 202，轮询到 reviewing/partial/failed | 未执行：没有项目 | 0 ms |

## 流程 3：私有资料上传与抽取

上传合成银行流水、合同 PDF、走访记录 → 等待处理 → 检查流水标准化/事实抽取/cn_private 规则 → 确认私有资料没有走云端模型（本机无 vLLM 时应降级为 LOCAL_MODEL_UNAVAILABLE）。

项目：`af23d8ad-80cb-4c82-a1b5-42250fe3624c`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 确定承载项目 | （本地） | — | 使用流程 1 的项目 | af23d8ad-80cb-4c82-a1b5-42250fe3624c（广东微容电子科技股份有限公司，回退到已有项目）（流程 1 未产出项目） | 0 ms |
| 2 | 生成合成资料 | （本地） | — | 银行流水 + 合同 PDF + 走访记录，且都带合成数据标记 | synthetic_bank_b_statement.csv(bank_statement), synthetic_contract_pv06_neg_02.pdf(contract), synthetic_visit_pv07_neg_01.docx(visit_record)（scripts/synthetic/generate.py（T35）+ 本次运行标记 9ccbc4168d1a） | 0 ms |
| 3 | 上传 bank_statement（synthetic_bank_b_statement.csv） | POST /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads | 502 UPSTREAM_UNAVAILABLE | 202，status=open 且 file_count=1 | UPSTREAM_UNAVAILABLE（vault unavailable）（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 119 ms |
| 4 | 上传 contract（synthetic_contract_pv06_neg_02.pdf） | POST /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads | 502 UPSTREAM_UNAVAILABLE | 202，status=open 且 file_count=1 | UPSTREAM_UNAVAILABLE（vault unavailable）（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 39 ms |
| 5 | 上传 visit_record（synthetic_visit_pv07_neg_01.docx） | POST /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads | 502 UPSTREAM_UNAVAILABLE | 202，status=open 且 file_count=1 | UPSTREAM_UNAVAILABLE（vault unavailable）（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 40 ms |
| 6 | 检查合同/走访抽取的失败码（应为 LOCAL_MODEL_UNAVAILABLE） | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/tasks | 200 | 每个本次上传的合同/走访 vault_import 任务 error_code 都是 local_model_unavailable | 0 个合同/走访任务，error_code=['无'] | 44 ms |
| 7 | 检查 cn_private 规则结果 | GET /projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest | 200 | 200，最近一次规则运行 rule_set_code=cn_private（PV-01～PV-07 覆盖率） | rule_set_code=cn_ipo | 33 ms |
| 8 | 审计私有资料未走云端模型 | （本地） | — | 任何私有资料都没有调用云端模型（失败码应为 local_model_unavailable 或流程失败） | 未执行/无法证明：三个批次都没有上传成功 | 0 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 最近规则集 | cn_ipo |
| 规则覆盖条目 | 8 |
| 项目 degraded_level | 3 |
| 本次上传任务错误码 | 无 |

- 私有资料按 doc_type 分三个批次上传（契约要求一个批次一个 doc_type），互不影响。

## 流程 4：底稿导出（sac_ipo）

对流程 1 的项目导出 sac_ipo 底稿包 → 下载 → 校验 zip 结构与 manifest（目录编号、文件哈希）。

项目：`af23d8ad-80cb-4c82-a1b5-42250fe3624c`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 获取内置 sac_ipo 模板 | GET /templates?kind=sac_ipo | 200 | 200，至少一个 is_builtin=true、status=validated 的 sac_ipo 模板 | 1 个 sac_ipo 模板 | 13 ms |
| 2 | 确定复核人 | GET /org/users?role=reviewer | 200 | 200，机构内存在不同于创建者的 reviewer | 未找到 reviewer | 12 ms |
| 3 | 复核完成（POST /review:complete） | （本地） | — | 202 | 未执行：无法取得复核人 token | 0 ms |

## 失败清单

### F1 1-3 建项目

- **现象**：NOT_IMPLEMENTED（bse projects are not implemented in M1）
- **HTTP 状态与错误码**：501 NOT_IMPLEMENTED
- **相关日志**：

```
[gateway] 2026-10-26 21:36:14.794 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "GET /api/v1/issuers/search?exchange=bse&q=%E7%A7%91%E6%8A%80&size=10 HTTP/1.1" 502
[gateway] 2026-10-26 21:36:19.090 | INFO     | httpx._client:_send_single_request:1025 - HTTP Request: GET http://ingest:8001/internal/ingest/issuers/search?exchange=bse&q=%E7%A7%91%E6%8A%80&page=1&size=10 "HTTP/1.1 200 OK"
[gateway] 2026-10-26 21:36:19.225 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "GET /api/v1/issuers/search?exchange=bse&q=%E7%A7%91%E6%8A%80&size=10 HTTP/1.1" 200
[gateway] 2026-10-26 21:36:19.251 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects HTTP/1.1" 501
[gateway] 2026-10-26 21:36:23.432 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects HTTP/1.1" 501
[gateway] 2026-10-26 21:36:25.628 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
[gateway] 2026-10-26 21:36:25.668 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
[gateway] 2026-10-26 21:36:25.708 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
```
- **根因所在文件**：services/gateway/src/nexus_gateway/routers/projects.py:268-270：exchange 为 bse/hkex 时抛 NOT_IMPLEMENTED，M2 的 BSE 采集器（services/ingest/.../adapters/bse.py）没有被 gateway 暴露

### F2 2-3 建项目

- **现象**：NOT_IMPLEMENTED（hkex projects are not implemented in M1）
- **HTTP 状态与错误码**：501 NOT_IMPLEMENTED
- **相关日志**：

```
[gateway] 2026-10-26 21:36:19.251 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects HTTP/1.1" 501
[gateway] 2026-10-26 21:36:23.417 | INFO     | httpx._client:_send_single_request:1025 - HTTP Request: GET http://ingest:8001/internal/ingest/issuers/search?exchange=hkex&q=%E9%9B%86%E5%9B%A2&page=1&size=10 "HTTP/1.1 200 OK"
[gateway] 2026-10-26 21:36:23.420 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "GET /api/v1/issuers/search?exchange=hkex&q=%E9%9B%86%E5%9B%A2&size=10 HTTP/1.1" 200
[gateway] 2026-10-26 21:36:23.432 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects HTTP/1.1" 501
[gateway] 2026-10-26 21:36:25.628 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
[gateway] 2026-10-26 21:36:25.668 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
[gateway] 2026-10-26 21:36:25.708 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
```
- **根因所在文件**：services/gateway/src/nexus_gateway/routers/projects.py:268-270：exchange 为 bse/hkex 时抛 NOT_IMPLEMENTED，M2 的 BSE 采集器（services/ingest/.../adapters/bse.py）没有被 gateway 暴露

### F3 3-3 上传 bank_statement（synthetic_bank_b_statement.csv）

- **现象**：UPSTREAM_UNAVAILABLE（vault unavailable）
- **HTTP 状态与错误码**：502 UPSTREAM_UNAVAILABLE
- **相关日志**：

```
[gateway] 2026-10-26 21:36:25.628 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
[gateway] 2026-10-26 21:36:25.668 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
[gateway] 2026-10-26 21:36:25.708 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
```
- **根因所在文件**：services/gateway/src/nexus_gateway/routers/uploads.py:211-300：上传时 `call_internal` 调 vault；gateway 容器没有 NEXUS_VAULT_URL（deploy/compose/env/common.env 未设置，packages/nexus-common/src/nexus_common/config.py:45 默认 http://localhost:8006，容器内 localhost 指向 gateway 自己），因此 502 UPSTREAM_UNAVAILABLE『vault unavailable』

### F4 3-4 上传 contract（synthetic_contract_pv06_neg_02.pdf）

- **现象**：UPSTREAM_UNAVAILABLE（vault unavailable）
- **HTTP 状态与错误码**：502 UPSTREAM_UNAVAILABLE
- **相关日志**：

```
[gateway] 2026-10-26 21:36:25.628 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
[gateway] 2026-10-26 21:36:25.668 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
[gateway] 2026-10-26 21:36:25.708 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
```
- **根因所在文件**：services/gateway/src/nexus_gateway/routers/uploads.py:211-300：上传时 `call_internal` 调 vault；gateway 容器没有 NEXUS_VAULT_URL（deploy/compose/env/common.env 未设置，packages/nexus-common/src/nexus_common/config.py:45 默认 http://localhost:8006，容器内 localhost 指向 gateway 自己），因此 502 UPSTREAM_UNAVAILABLE『vault unavailable』

### F5 3-5 上传 visit_record（synthetic_visit_pv07_neg_01.docx）

- **现象**：UPSTREAM_UNAVAILABLE（vault unavailable）
- **HTTP 状态与错误码**：502 UPSTREAM_UNAVAILABLE
- **相关日志**：

```
[gateway] 2026-10-26 21:36:25.628 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
[gateway] 2026-10-26 21:36:25.668 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
[gateway] 2026-10-26 21:36:25.708 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "POST /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/uploads HTTP/1.1" 502
```
- **根因所在文件**：services/gateway/src/nexus_gateway/routers/uploads.py:211-300：上传时 `call_internal` 调 vault；gateway 容器没有 NEXUS_VAULT_URL（deploy/compose/env/common.env 未设置，packages/nexus-common/src/nexus_common/config.py:45 默认 http://localhost:8006，容器内 localhost 指向 gateway 自己），因此 502 UPSTREAM_UNAVAILABLE『vault unavailable』

### F6 3-6 检查合同/走访抽取的失败码（应为 LOCAL_MODEL_UNAVAILABLE）

- **现象**：0 个合同/走访任务，error_code=['无']
- **HTTP 状态与错误码**：200
- **相关日志**：（未采集到关键行）
- **根因所在文件**：services/vault/src/nexus_vault/service/private_llm.py:48-49 对 TransientError 直接 re-raise（希望 Celery 重试），而 nexus_common/llm/__init__.py:122 把 vLLM 连接失败包装成 TransientError；若重试期间熔断器未打开，任务最终以 upstream_unavailable 结束，而不是契约里的 LOCAL_MODEL_UNAVAILABLE

### F7 3-7 检查 cn_private 规则结果

- **现象**：rule_set_code=cn_ipo
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[gateway] 2026-10-26 21:36:25.779 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "GET /api/v1/projects/af23d8ad-80cb-4c82-a1b5-42250fe3624c/rule-runs/latest HTTP/1.1" 200
```
- **根因所在文件**：services/agent/src/nexus_agent/service/runs.py:41-45 `RULE_SET_BY_SCENARIO` 没有 cn_private 映射；vault 导入流水后也没有派发规则运行（services/vault/src/nexus_vault/tasks.py）

### F8 4-2 确定复核人

- **现象**：未找到 reviewer
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[gateway] 2026-10-26 21:36:25.896 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:55056 - "GET /api/v1/org/users?role=reviewer HTTP/1.1" 200
```
- **根因所在文件**：

> ⚠️ 失败清单缺字段：F6 缺少 logs；F8 缺少 root_cause
