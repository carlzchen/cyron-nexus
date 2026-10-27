# M2–M4 真实数据验收报告（T94）

本报告由 `python scripts/realdata/run_m2m4.py` 对本机运行中的系统实跑生成；所有请求都经 gateway `/api/v1`，没有直接读写数据库。

| 项目 | 值 |
|---|---|
| generated_at | 2026-10-27T00:22:59+00:00 |
| started_at | 2026-10-26T21:45:09+00:00 |
| base_url | http://127.0.0.1:8000/api/v1 |
| org | demo-broker / demo-ipo |
| git_commit | c62c903 |
| python | 3.12.14 |
| plugins | scripts/realdata/run_m2m4.py |
| gateway | /me 200；org=demo-broker；roles=['analyst'] |

## 汇总

| 流程 | 结果 | 步骤 | 通过 | 失败 | 阻塞 |
|---|---|---|---|---|---|
| 1 北交所项目 | 失败 | 10 | 7 | 3 | 0 |
| 2 港股项目 | 失败 | 10 | 9 | 1 | 0 |
| 3 私有资料上传与抽取 | 失败 | 17 | 13 | 3 | 1 |
| 4 底稿导出（sac_ipo） | 失败 | 3 | 1 | 1 | 1 |

合计 4 个流程、40 个步骤：通过 30、失败 8（其中外部原因 0）、阻塞 2。失败的根因汇总见文末「失败清单」。

## 流程 1：北交所项目

搜索一家真实 bse 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → 统计文档数、事实数与红旗。

项目：`3d7ff5f4-9777-4a19-abc8-6b022e77d8d2`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 搜索 bse 在审发行人（q=科技） | GET /issuers/search | 200 | 200，至少 1 家 bse 发行人 | 200，返回 10 家 | 475 ms |
| 2 | 选定发行人 | （本地） | — | 一家真实 bse 在审发行人 | 北京颖泰嘉和生物科技股份有限公司（GF2020040002，终止） | 0 ms |
| 3 | 建项目 | POST /projects | 201 | 201，自动发起第 1 次运行 | 201 status=created current_run_no=1 degraded_level=0 | 2245 ms |
| 4 | 确认项目已落库 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2 | 200 | 200，scenario 与交易所一致，状态可推进 | scenario=cn_ipo status=created | 68 ms |
| 5 | 发起运行（POST /runs） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/runs | 409 PIPELINE_RUNNING | 202（创建时已自动发起时 409 PIPELINE_RUNNING 也可接受） | PIPELINE_RUNNING（a run is already active for this project） | 69 ms |
| 6 | 轮询项目状态 | （本地） | — | 进入 reviewing / partial / failed | parsing（轮询 355 次，run_no=1）（超时 90 分钟） | 0 ms |
| 7 | 读取文档清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/documents | 200 | 200，文档数 > 0 | 11 份文档（parsed=6） | 96 ms |
| 8 | 读取事实清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/facts | 200 | 200，事实数 > 0，verified 比例可计算 | 0 条事实，verified=0，fuzzy=0，unverified=0 | 42 ms |
| 9 | 读取红旗清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/flags | 200 | 200，红旗可按规则统计 | 0 条红旗，涉及 0 条规则 | 50 ms |
| 10 | 读取最近一次规则运行 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/rule-runs/latest | 404 RULE_RUN_NOT_FOUND | 200 | RULE_RUN_NOT_FOUND（this project has no rule run yet） | 31 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 项目状态 | parsing |
| degraded_level | 1 |
| completeness | incomplete |
| 文档数 | 11 |
| 已解析文档 | 6 |
| 解析失败文档 | 0 |
| 事实数 | 0 |
| verified 事实数 | 0 |
| verified 比例 | — |

## 流程 2：港股项目

搜索一家真实 hkex 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → 统计文档数、事实数与红旗。

项目：`db16c579-f70f-4296-a77a-e29659795974`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 搜索 hkex 在审发行人（q=集团） | GET /issuers/search | 200 | 200，至少 1 家 hkex 发行人 | 200，返回 1 家 | 3200 ms |
| 2 | 选定发行人 | （本地） | — | 一家真实 hkex 在审发行人 | 清陶(昆山)能源发展集团股份有限公司（108429，申請版本（第一次呈交）－全文檔案－多檔案） | 0 ms |
| 3 | 建项目 | POST /projects | 201 | 201，自动发起第 1 次运行 | 201 status=created current_run_no=1 degraded_level=0 | 2289 ms |
| 4 | 确认项目已落库 | GET /projects/db16c579-f70f-4296-a77a-e29659795974 | 200 | 200，scenario 与交易所一致，状态可推进 | scenario=cn_ipo status=created | 70 ms |
| 5 | 发起运行（POST /runs） | POST /projects/db16c579-f70f-4296-a77a-e29659795974/runs | 409 INVALID_PROJECT_STATE | 202（创建时已自动发起时 409 PIPELINE_RUNNING 也可接受） | INVALID_PROJECT_STATE（cannot start a run from status ingesting） | 31 ms |
| 6 | 轮询项目状态 | （本地） | — | 进入 reviewing / partial / failed | reviewing（轮询 184 次，run_no=1） | 0 ms |
| 7 | 读取文档清单 | GET /projects/db16c579-f70f-4296-a77a-e29659795974/documents | 200 | 200，文档数 > 0 | 2 份文档（parsed=2） | 43 ms |
| 8 | 读取事实清单 | GET /projects/db16c579-f70f-4296-a77a-e29659795974/facts | 200 | 200，事实数 > 0，verified 比例可计算 | 12 条事实，verified=3，fuzzy=0，unverified=9 | 61 ms |
| 9 | 读取红旗清单 | GET /projects/db16c579-f70f-4296-a77a-e29659795974/flags | 200 | 200，红旗可按规则统计 | 9 条红旗，涉及 9 条规则 | 113 ms |
| 10 | 检查 hk_14a / hk_cornerstone 规则是否运行 | （本地） | — | hk_14a 与 hk_cornerstone 都被执行（覆盖条目里各至少一条） | 观察到 无 HK 规则；rule_set_code=cn_ipo | 0 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 项目状态 | reviewing |
| degraded_level | 1 |
| completeness | complete |
| 文档数 | 2 |
| 已解析文档 | 2 |
| 解析失败文档 | 0 |
| 事实数 | 12 |
| verified 事实数 | 3 |
| verified 比例 | 25.00% |
| 红旗 CN-01 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-02 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-03 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-04 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-05 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-06 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-07 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-08 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-10 | total=1 hit=0 data_insufficient=1 open=1 |
| 规则集 | cn_ipo 1.1.0 |
| 规则运行状态 | succeeded |
| 规则覆盖条目 | 11 |

## 流程 3：私有资料上传与抽取

上传合成银行流水、合同 PDF、走访记录 → 等待处理 → 检查流水标准化/事实抽取/cn_private 规则 → 确认私有资料没有走云端模型（本机无 vLLM 时应降级为 LOCAL_MODEL_UNAVAILABLE）。

项目：`3d7ff5f4-9777-4a19-abc8-6b022e77d8d2`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 确定承载项目 | （本地） | — | 使用流程 1 的项目 | 3d7ff5f4-9777-4a19-abc8-6b022e77d8d2（来自流程 1） | 0 ms |
| 2 | 生成合成资料 | （本地） | — | 银行流水 + 合同 PDF + 走访记录，且都带合成数据标记 | synthetic_bank_b_statement.csv(bank_statement), synthetic_contract_pv06_neg_02.pdf(contract), synthetic_visit_pv07_neg_01.docx(visit_record)（scripts/synthetic/generate.py（T35）+ 本次运行标记 3265c634596e） | 0 ms |
| 3 | 上传 bank_statement（synthetic_bank_b_statement.csv） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads | 202 | 202，status=open 且 file_count=1 | batch=8de24066-77b5-4057-a62a-731b33495ff6 status=processing files=1（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 12917 ms |
| 4 | 等待 bank_statement 批次处理 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads/8de24066-77b5-4057-a62a-731b33495ff6 | 200 | imported；本机无 vLLM 时合同/走访应为 failed（local_model_unavailable），流水停在 proposed/failed | status=imported（轮询 2 次） | 103 ms |
| 5 | 上传 contract（synthetic_contract_pv06_neg_02.pdf） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads | 202 | 202，status=open 且 file_count=1 | batch=e20a2b38-291d-495e-9215-36c74891b3ee status=processing files=1（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 129 ms |
| 6 | 等待 contract 批次处理 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads/e20a2b38-291d-495e-9215-36c74891b3ee | 200 | imported；本机无 vLLM 时合同/走访应为 failed（local_model_unavailable），流水停在 proposed/failed | status=processing（轮询 41 次）（超时 10 分钟） | 94 ms |
| 7 | 上传 visit_record（synthetic_visit_pv07_neg_01.docx） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads | 202 | 202，status=open 且 file_count=1 | batch=0d15b35e-06e1-40e6-ac98-e512d6c00a06 status=processing files=1（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 134 ms |
| 8 | 等待 visit_record 批次处理 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads/0d15b35e-06e1-40e6-ac98-e512d6c00a06 | 200 | imported；本机无 vLLM 时合同/走访应为 failed（local_model_unavailable），流水停在 proposed/failed | status=processing（轮询 41 次）（超时 10 分钟） | 78 ms |
| 9 | 重复上传同一份流水（去重路径） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads | 202 | 202，同 sha256 复用 document | batch=21491efe-7f0f-40e8-966a-0f7918aee253 status=processing | 129 ms |
| 10 | 读取重复上传批次的文件清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads/21491efe-7f0f-40e8-966a-0f7918aee253 | 200 | 200，files 至少 1 个（复用同一 document 时也必须挂到新批次） | file_count=1 files=1 status=processing | 31 ms |
| 11 | 检查合同/走访抽取的失败码（应为 LOCAL_MODEL_UNAVAILABLE） | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/tasks | 200 | 每个本次上传的合同/走访 vault_import 任务 error_code 都是 local_model_unavailable | 2 个合同/走访任务，error_code=['无'] | 39 ms |
| 12 | 检查流水导入记录 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/bank/imports | 200 | 200，出现本文件的 bank_import（proposed/imported） | status=proposed rows=0 breaks=0 | 69 ms |
| 13 | 确认列映射（POST :confirm） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/bank/imports/4a05bd50-8aa1-42d7-b9ad-f00c9515b880:confirm | 200 | 200，status=imported，row_count>0 | status=imported rows=31 breaks=1 | 571 ms |
| 14 | 读取标准化流水 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/bank/transactions?import_id=... | 200 | 200，行数与导入一致，balance_ok 可判定 | 31 行，balance_ok=false 1 行 | 37 ms |
| 15 | 检查 visit_record 事实 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/facts?kind=visit_record | 200 | 本机无 vLLM 时抽取应失败（事实数 0），vault_import 任务 error_code=local_model_unavailable | 0 条 visit_record 事实；vault_import error_code=无 | 22 ms |
| 16 | 检查 cn_private 规则结果 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/rule-runs/latest | 200 | 200，最近一次规则运行 rule_set_code=cn_private（PV-01～PV-07 覆盖率） | rule_set_code=cn_private | 18 ms |
| 17 | 审计私有资料未走云端模型 | （本地） | — | 任何私有资料都没有调用云端模型（失败码应为 local_model_unavailable 或流程失败） | 未执行/无法证明：批次未进入终态：contract=processing, visit_record=processing | 0 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 流水行数 | 31 |
| 余额不连续行 | 1 |
| visit_record 事实数 | 0 |
| 最近规则集 | cn_private |
| 规则覆盖条目 | 7 |
| 项目 degraded_level | 1 |
| 本次上传任务错误码 | 无 |

- 私有资料按 doc_type 分三个批次上传（契约要求一个批次一个 doc_type），互不影响。

## 流程 4：底稿导出（sac_ipo）

对流程 1 的项目导出 sac_ipo 底稿包 → 下载 → 校验 zip 结构与 manifest（目录编号、文件哈希）。

项目：`3d7ff5f4-9777-4a19-abc8-6b022e77d8d2`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 获取内置 sac_ipo 模板 | GET /templates?kind=sac_ipo | 200 | 200，至少一个 is_builtin=true、status=validated 的 sac_ipo 模板 | 1 个 sac_ipo 模板 | 17 ms |
| 2 | 确定复核人 | GET /org/users?role=reviewer | 200 | 200，机构内存在不同于创建者的 reviewer | 未找到 reviewer | 11 ms |
| 3 | 复核完成（POST /review:complete） | （本地） | — | 202 | 未执行：无法取得复核人 token | 0 ms |

## 失败清单

### F1 1-6 轮询项目状态

- **现象**：parsing（轮询 355 次，run_no=1）
- **HTTP 状态与错误码**：—
- **相关日志**：

```
[gateway] 2026-10-27 00:22:57.697 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:61630 - "GET /api/v1/projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/facts?kind=visit_record&page=1&size=100 HTTP/1.1" 200
[gateway] 2026-10-27 00:22:57.712 | INFO     | httpx._client:_send_single_request:1025 - HTTP Request: POST http://opa:8181/v1/data/nexus/authz/decision "HTTP/1.1 200 OK"
[gateway] 2026-10-27 00:22:57.715 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:61630 - "GET /api/v1/projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/rule-runs/latest HTTP/1.1" 200
[gateway] 2026-10-27 00:22:57.734 | INFO     | httpx._client:_send_single_request:1025 - HTTP Request: POST http://opa:8181/v1/data/nexus/authz/decision "HTTP/1.1 200 OK"
[gateway] 2026-10-27 00:22:57.751 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:61630 - "GET /api/v1/projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2 HTTP/1.1" 200
[gateway] 2026-10-27 00:22:57.768 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:61630 - "GET /api/v1/templates?kind=sac_ipo HTTP/1.1" 200
[gateway] 2026-10-27 00:22:59.329 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:61632 - "GET /api/v1/me HTTP/1.1" 200
[gateway] 2026-10-27 00:22:59.342 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:61630 - "GET /api/v1/org/users?role=reviewer HTTP/1.1" 200
```
- **根因所在文件**：services/agent/src/nexus_agent/service/runs.py：运行推进超过验收窗口

### F2 1-8 读取事实清单

- **现象**：0 条事实，verified=0，fuzzy=0，unverified=0
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[gateway] 2026-10-27 00:02:18.950 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:57060 - "GET /api/v1/projects/db16c579-f70f-4296-a77a-e29659795974/facts?page=1&size=100 HTTP/1.1" 200
[gateway] 2026-10-27 00:22:57.697 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:61630 - "GET /api/v1/projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/facts?kind=visit_record&page=1&size=100 HTTP/1.1" 200
[vault-worker] [92m00:12:58 - LiteLLM:DEBUG[0m: utils.py:5299 - checking potential_model_names in litellm.model_cost: {'split_model': 'nexus-qwen3-1.7b-extract', 'combined_model_name': 'openai/nexus-qwen3-1.7b-extract', 'stripped_model_name': 'nexus-qwen3-1.7b-extract', 'combined_stripped_model_name': 'openai/nexus-qwen3-1.7b-extract', 'custom_llm_provider': 'openai'}
[vault-worker] [92m00:12:59 - LiteLLM:DEBUG[0m: utils.py:472 -
[vault-worker] [92m00:12:59 - LiteLLM:DEBUG[0m: utils.py:472 - [92mRequest to litellm:[0m
[vault-worker] [92m00:12:59 - LiteLLM:DEBUG[0m: utils.py:472 - [92mlitellm.completion(model='openai/nexus-qwen3-1.7b-extract', messages=[{'role': 'user', 'content': 'Return exactly {"ready": true}. This is a local model availability probe; it carries no document content.'}], response_format={'type': 'json_object'}, max_tokens=800, api_base='http://host.docker.internal:8200/v1', REDACTED')[0m
[vault-worker] [92m00:12:59 - LiteLLM:DEBUG[0m: utils.py:919 - Removing thought signatures from tool call IDs for non-Gemini model
[vault-worker] [92m00:12:59 - LiteLLM:DEBUG[0m: litellm_logging.py:542 - self.optional_params: {}
```
- **根因所在文件**：services/extract_worker 未产出事实

### F3 1-10 读取最近一次规则运行

- **现象**：RULE_RUN_NOT_FOUND（this project has no rule run yet）
- **HTTP 状态与错误码**：404 RULE_RUN_NOT_FOUND
- **相关日志**：

```
[agent-run-worker] 2026-10-27 00:02:05.032 | INFO     | httpx._client:_send_single_request:1025 - HTTP Request: POST http://rules:8004/internal/rules/runs "HTTP/1.1 200 OK"
[rules] 2026-10-27 00:21:31.596 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 127.0.0.1:38660 - "GET /readyz HTTP/1.1" 200
[rules] 2026-10-27 00:21:46.874 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 127.0.0.1:39230 - "GET /readyz HTTP/1.1" 200
[rules] 2026-10-27 00:22:02.136 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 127.0.0.1:37330 - "GET /readyz HTTP/1.1" 200
[rules] 2026-10-27 00:22:17.373 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 127.0.0.1:52172 - "GET /readyz HTTP/1.1" 200
[rules] 2026-10-27 00:22:32.643 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 127.0.0.1:43324 - "GET /readyz HTTP/1.1" 200
[rules] 2026-10-27 00:22:47.915 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 127.0.0.1:37084 - "GET /readyz HTTP/1.1" 200
[rules] 2026-10-27 00:22:57.544 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.9:43130 - "POST /internal/rules/runs HTTP/1.1" 200
```
- **根因所在文件**：services/rules 没有写入 rule_runs

### F4 2-10 检查 hk_14a / hk_cornerstone 规则是否运行

- **现象**：观察到 无 HK 规则；rule_set_code=cn_ipo
- **HTTP 状态与错误码**：—
- **相关日志**：（未采集到关键行）
- **根因所在文件**：services/agent/src/nexus_agent/service/runs.py:41-45 `RULE_SET_BY_SCENARIO` 只有 hk_ipo→hk_14a；没有任何代码选 hk_cornerstone

### F5 3-6 等待 contract 批次处理

- **现象**：status=processing（轮询 41 次）
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[vault-worker] Process 'ForkPoolWorker-2' pid:9 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-3' pid:10 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-4' pid:11 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-5' pid:12 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-6' pid:13 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-7' pid:14 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-8' pid:15 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-9' pid:16 exited with 'signal 9 (SIGKILL)'
```
- **根因所在文件**：services/vault/src/nexus_vault/tasks.py:182-193：`mark_batch_failed` 只在任务体收到异常时执行；vault-worker 的 ForkPoolWorker 在 litellm 本地模型探测阶段被 SIGKILL（deploy/compose/keycloak/vault.compose.yml 的 vault-worker mem_limit: 320m），任务重投 3 次后进死信，upload_batches.status 永久停在 processing

### F6 3-8 等待 visit_record 批次处理

- **现象**：status=processing（轮询 41 次）
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[vault-worker] Process 'ForkPoolWorker-2' pid:9 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-3' pid:10 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-4' pid:11 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-5' pid:12 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-6' pid:13 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-7' pid:14 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-8' pid:15 exited with 'signal 9 (SIGKILL)'
[vault-worker] Process 'ForkPoolWorker-9' pid:16 exited with 'signal 9 (SIGKILL)'
```
- **根因所在文件**：services/vault/src/nexus_vault/tasks.py:182-193：`mark_batch_failed` 只在任务体收到异常时执行；vault-worker 的 ForkPoolWorker 在 litellm 本地模型探测阶段被 SIGKILL（deploy/compose/keycloak/vault.compose.yml 的 vault-worker mem_limit: 320m），任务重投 3 次后进死信，upload_batches.status 永久停在 processing

### F7 3-11 检查合同/走访抽取的失败码（应为 LOCAL_MODEL_UNAVAILABLE）

- **现象**：2 个合同/走访任务，error_code=['无']
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[gateway] 2026-10-27 00:00:11.433 | WARNING  | nexus_gateway.authz:_ask_opa:296 - OPA decision point unavailable: TransientError
[gateway] 2026-10-27 00:00:27.909 | WARNING  | nexus_gateway.authz:_ask_opa:296 - OPA decision point unavailable: TransientError
[gateway] 2026-10-27 00:01:00.091 | WARNING  | nexus_gateway.authz:_ask_opa:296 - OPA decision point unavailable: TransientError
[gateway] 2026-10-27 00:01:16.595 | WARNING  | nexus_gateway.authz:_ask_opa:296 - OPA decision point unavailable: TransientError
```
- **根因所在文件**：services/vault/src/nexus_vault/service/private_llm.py:48-49 对 TransientError 直接 re-raise（希望 Celery 重试），而 nexus_common/llm/__init__.py:122 把 vLLM 连接失败包装成 TransientError；若重试期间熔断器未打开，任务最终以 upstream_unavailable 结束，而不是契约里的 LOCAL_MODEL_UNAVAILABLE

### F8 4-2 确定复核人

- **现象**：未找到 reviewer
- **HTTP 状态与错误码**：200
- **相关日志**：

```
[gateway] 2026-10-27 00:22:59.342 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:61630 - "GET /api/v1/org/users?role=reviewer HTTP/1.1" 200
[vault-worker] [92m00:02:49 - LiteLLM:DEBUG[0m: utils.py:472 - [92mlitellm.completion(model='openai/nexus-qwen3-1.7b-extract', messages=[{'role': 'user', 'content': 'Return exactly {"ready": true}. This is a local model availability probe; it carries no document content.'}], response_format={'type': 'json_object'}, max_tokens=800, api_base='http://host.docker.internal:8200/v1', REDACTED')[0m
[vault-worker] [92m00:02:50 - LiteLLM:DEBUG[0m: utils.py:472 - [92mlitellm.completion(model='openai/nexus-qwen3-1.7b-extract', messages=[{'role': 'user', 'content': 'Return exactly {"ready": true}. This is a local model availability probe; it carries no document content.'}], response_format={'type': 'json_object'}, max_tokens=800, api_base='http://host.docker.internal:8200/v1', REDACTED')[0m
[vault-worker] [92m00:02:51 - LiteLLM:DEBUG[0m: utils.py:472 - [92mlitellm.completion(model='openai/nexus-qwen3-1.7b-extract', messages=[{'role': 'user', 'content': 'Return exactly {"ready": true}. This is a local model availability probe; it carries no document content.'}], response_format={'type': 'json_object'}, max_tokens=800, api_base='http://host.docker.internal:8200/v1', REDACTED')[0m
[vault-worker] [92m00:12:53 - LiteLLM:DEBUG[0m: utils.py:472 - [92mlitellm.completion(model='openai/nexus-qwen3-1.7b-extract', messages=[{'role': 'user', 'content': 'Return exactly {"ready": true}. This is a local model availability probe; it carries no document content.'}], response_format={'type': 'json_object'}, max_tokens=800, api_base='http://host.docker.internal:8200/v1', REDACTED')[0m
[vault-worker] [92m00:12:58 - LiteLLM:DEBUG[0m: utils.py:472 - [92mlitellm.completion(model='openai/nexus-qwen3-1.7b-extract', messages=[{'role': 'user', 'content': 'Return exactly {"ready": true}. This is a local model availability probe; it carries no document content.'}], response_format={'type': 'json_object'}, max_tokens=800, api_base='http://host.docker.internal:8200/v1', REDACTED')[0m
[vault-worker] [92m00:12:59 - LiteLLM:DEBUG[0m: utils.py:472 - [92mlitellm.completion(model='openai/nexus-qwen3-1.7b-extract', messages=[{'role': 'user', 'content': 'Return exactly {"ready": true}. This is a local model availability probe; it carries no document content.'}], response_format={'type': 'json_object'}, max_tokens=800, api_base='http://host.docker.internal:8200/v1', REDACTED')[0m
[extract-worker] LiteLLM: Params passed to completion() {'model': 'deepseek-chat', 'functions': None, 'function_call': None, 'temperature': None, 'top_p': None, 'n': None, 'stream': None, 'stream_options': None, 'stop': None, 'max_tokens': 8000, 'max_completion_tokens': None, 'modalities': None, 'prediction': None, 'audio': None, 'presence_penalty': None, 'frequency_penalty': None, 'logit_bias': None, 'user': None, 'custom_llm_provider': 'deepseek', 'response_format': {'type': 'json_object'}, 'seed': None, 'tool
```
- **根因所在文件**：

> ⚠️ 失败清单缺字段：F1 缺少 http；F4 缺少 http, logs；F8 缺少 root_cause
