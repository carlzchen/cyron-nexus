# M2–M4 真实数据验收报告（T94）

本报告由 `python scripts/realdata/run_m2m4.py` 对本机运行中的系统实跑生成；所有请求都经 gateway `/api/v1`，没有直接读写数据库。

| 项目 | 值 |
|---|---|
| generated_at | 2026-10-27T01:47:23+00:00 |
| started_at | 2026-10-27T01:40:14+00:00 |
| base_url | http://127.0.0.1:8000/api/v1 |
| org | demo-broker / demo-ipo |
| git_commit | 4e1dc1f |
| python | 3.12.14 |
| plugins | scripts/realdata/run_m2m4.py |
| gateway | /me 200；org=demo-broker；roles=['analyst'] |

## 汇总

| 流程 | 结果 | 步骤 | 通过 | 失败 | 阻塞 |
|---|---|---|---|---|---|
| 1 北交所项目 | 通过 | 9 | 9 | 0 | 0 |
| 2 港股项目 | 通过 | 10 | 10 | 0 | 0 |
| 3 私有资料上传与抽取 | 通过 | 17 | 17 | 0 | 0 |
| 4 底稿导出（sac_ipo） | 失败 | 7 | 6 | 1 | 0 |

合计 4 个流程、43 个步骤：通过 42、失败 1（其中外部原因 0）、阻塞 0。失败的根因汇总见文末「失败清单」。

## 流程 1：北交所项目

搜索一家真实 bse 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → 统计文档数、事实数与红旗。

项目：`3d7ff5f4-9777-4a19-abc8-6b022e77d8d2`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 搜索 bse 在审发行人（q=科技） | GET /issuers/search | 200 | 200，至少 1 家 bse 发行人 | 200，返回 10 家 | 410 ms |
| 2 | 选定发行人 | （本地） | — | 一家真实 bse 在审发行人 | 北京颖泰嘉和生物科技股份有限公司（GF2020040002，终止） | 0 ms |
| 3 | 建项目 | POST /projects | 409 PROJECT_EXISTS | 201，自动发起第 1 次运行 | PROJECT_EXISTS（a project for this issuer already exists） | 99 ms |
| 4 | 确认项目已落库 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2 | 200 | 200，scenario 与交易所一致，状态可推进 | scenario=cn_ipo status=reviewing | 60 ms |
| 5 | 发起运行（POST /runs） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/runs | 202 | 202（创建时已自动发起时 409 PIPELINE_RUNNING 也可接受；reviewing 中的已有项目先取消再发起） | 202 status=partial | 139 ms |
| 6 | 轮询项目状态 | （本地） | — | 进入 reviewing / partial / failed | reviewing（轮询 4 次，run_no=5） | 0 ms |
| 7 | 读取文档清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/documents | 200 | 200，文档数 > 0 | 29 份文档（parsed=12） | 45 ms |
| 8 | 读取事实清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/facts | 200 | 200，事实数 > 0，verified 比例可计算 | 210 条事实，verified=210，fuzzy=0，unverified=0 | 24 ms |
| 9 | 读取红旗清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/flags | 200 | 200，红旗可按规则统计 | 16 条红旗，涉及 16 条规则 | 47 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 项目状态 | reviewing |
| degraded_level | 1 |
| completeness | complete |
| 文档数 | 29 |
| 已解析文档 | 12 |
| 解析失败文档 | 0 |
| 事实数 | 210 |
| verified 事实数 | 210 |
| verified 比例 | 100.00% |
| 红旗 CN-01 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-02 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-03 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-04 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-05 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-06 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-07 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-08 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 CN-10 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 PV-01 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 PV-02 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 PV-03 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 PV-04 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 PV-05 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 PV-06 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 PV-07 | total=1 hit=0 data_insufficient=1 open=1 |
| 规则集 | cn_private 1.0.0 |
| 规则运行状态 | succeeded |
| 规则覆盖条目 | 7 |

## 流程 2：港股项目

搜索一家真实 hkex 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → 统计文档数、事实数与红旗。

项目：`db16c579-f70f-4296-a77a-e29659795974`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 搜索 hkex 在审发行人（q=集团） | GET /issuers/search | 200 | 200，至少 1 家 hkex 发行人 | 200，返回 1 家 | 3330 ms |
| 2 | 选定发行人 | （本地） | — | 一家真实 hkex 在审发行人 | 清陶(昆山)能源发展集团股份有限公司（108429，申請版本（第一次呈交）－全文檔案－多檔案） | 0 ms |
| 3 | 建项目 | POST /projects | 409 PROJECT_EXISTS | 201，自动发起第 1 次运行 | PROJECT_EXISTS（a project for this issuer already exists） | 22 ms |
| 4 | 确认项目已落库 | GET /projects/db16c579-f70f-4296-a77a-e29659795974 | 200 | 200，scenario 与交易所一致，状态可推进 | scenario=hk_ipo status=reviewing | 29 ms |
| 5 | 发起运行（POST /runs） | POST /projects/db16c579-f70f-4296-a77a-e29659795974/runs | 202 | 202（创建时已自动发起时 409 PIPELINE_RUNNING 也可接受；reviewing 中的已有项目先取消再发起） | 202 status=partial | 94 ms |
| 6 | 轮询项目状态 | （本地） | — | 进入 reviewing / partial / failed | reviewing（轮询 1 次，run_no=5） | 0 ms |
| 7 | 读取文档清单 | GET /projects/db16c579-f70f-4296-a77a-e29659795974/documents | 200 | 200，文档数 > 0 | 2 份文档（parsed=2） | 24 ms |
| 8 | 读取事实清单 | GET /projects/db16c579-f70f-4296-a77a-e29659795974/facts | 200 | 200，事实数 > 0，verified 比例可计算 | 12 条事实，verified=3，fuzzy=0，unverified=9 | 34 ms |
| 9 | 读取红旗清单 | GET /projects/db16c579-f70f-4296-a77a-e29659795974/flags | 200 | 200，红旗可按规则统计 | 15 条红旗，涉及 15 条规则 | 42 ms |
| 10 | 检查 hk_14a / hk_cornerstone 规则是否运行 | （本地） | — | hk_14a 与 hk_cornerstone 都被执行（覆盖条目里各至少一条） | 观察到 hk_14a, hk_cornerstone；rule_set_code=hk_cornerstone | 0 ms |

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
| 红旗 HK-01 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 HK-02 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 HK-03 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 HK-04 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 HK-05 | total=1 hit=0 data_insufficient=1 open=1 |
| 红旗 HKC-01 | total=1 hit=0 data_insufficient=1 open=1 |
| 规则集 | hk_cornerstone 1.0.0 |
| 规则运行状态 | succeeded |
| 规则覆盖条目 | 1 |

## 流程 3：私有资料上传与抽取

上传合成银行流水、合同 PDF、走访记录 → 等待处理 → 检查流水标准化/事实抽取/cn_private 规则 → 确认私有资料没有走云端模型（本机无 vLLM 时应降级为 LOCAL_MODEL_UNAVAILABLE）。

项目：`3d7ff5f4-9777-4a19-abc8-6b022e77d8d2`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 确定承载项目 | （本地） | — | 使用流程 1 的项目 | 3d7ff5f4-9777-4a19-abc8-6b022e77d8d2（来自流程 1） | 0 ms |
| 2 | 生成合成资料 | （本地） | — | 银行流水 + 合同 PDF + 走访记录，且都带合成数据标记 | synthetic_bank_b_statement.csv(bank_statement), synthetic_contract_pv06_neg_02.pdf(contract), synthetic_visit_pv07_neg_01.docx(visit_record)（scripts/synthetic/generate.py（T35）+ 本次运行标记 2ef1f3fc38dd） | 0 ms |
| 3 | 上传 bank_statement（synthetic_bank_b_statement.csv） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads | 202 | 202，status=open 且 file_count=1 | batch=b749701c-ab92-4930-bb32-214f25a57518 status=processing files=1（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 201 ms |
| 4 | 等待 bank_statement 批次处理 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads/b749701c-ab92-4930-bb32-214f25a57518 | 200 | imported；本机无 vLLM 时合同/走访应为 failed（local_model_unavailable），流水停在 proposed/failed | status=imported（轮询 2 次） | 123 ms |
| 5 | 上传 contract（synthetic_contract_pv06_neg_02.pdf） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads | 202 | 202，status=open 且 file_count=1 | batch=e134fa03-875b-4ba3-86a0-2d10f969fd88 status=processing files=1（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 103 ms |
| 6 | 等待 contract 批次处理 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads/e134fa03-875b-4ba3-86a0-2d10f969fd88 | 200 | imported；本机无 vLLM 时合同/走访应为 failed（local_model_unavailable），流水停在 proposed/failed | status=failed（轮询 2 次） | 83 ms |
| 7 | 上传 visit_record（synthetic_visit_pv07_neg_01.docx） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads | 202 | 202，status=open 且 file_count=1 | batch=b22abdfe-1d0c-4cf6-8165-8a669ba998b8 status=processing files=1（契约写 status=open；worker 抢先处理时返回 processing（同一语义）） | 118 ms |
| 8 | 等待 visit_record 批次处理 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads/b22abdfe-1d0c-4cf6-8165-8a669ba998b8 | 200 | imported；本机无 vLLM 时合同/走访应为 failed（local_model_unavailable），流水停在 proposed/failed | status=failed（轮询 2 次） | 68 ms |
| 9 | 重复上传同一份流水（去重路径） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads | 202 | 202，同 sha256 复用 document | batch=34b39589-9a43-4af9-bad2-4d8cff7df067 status=processing | 95 ms |
| 10 | 读取重复上传批次的文件清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/uploads/34b39589-9a43-4af9-bad2-4d8cff7df067 | 200 | 200，files 至少 1 个（复用同一 document 时也必须挂到新批次） | file_count=1 files=1 status=imported | 30 ms |
| 11 | 检查合同/走访抽取的失败码（应为 LOCAL_MODEL_UNAVAILABLE） | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/tasks | 200 | 每个本次上传的合同/走访 vault_import 任务 error_code 都是 local_model_unavailable | 2 个合同/走访任务，error_code=['local_model_unavailable'] | 31 ms |
| 12 | 检查流水导入记录 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/bank/imports | 200 | 200，出现本文件的 bank_import（proposed/imported） | status=proposed rows=0 breaks=0 | 27 ms |
| 13 | 确认列映射（POST :confirm） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/bank/imports/f9eb48d4-c71d-429c-b5b3-fa85d7a2339d:confirm | 200 | 200，status=imported，row_count>0 | status=imported rows=31 breaks=1 | 383 ms |
| 14 | 读取标准化流水 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/bank/transactions?import_id=... | 200 | 200，行数与导入一致，balance_ok 可判定 | 31 行，balance_ok=false 1 行 | 37 ms |
| 15 | 检查 visit_record 事实 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/facts?kind=visit_record | 200 | 本机无 vLLM 时抽取应失败（事实数 0），vault_import 任务 error_code=local_model_unavailable | 0 条 visit_record 事实；vault_import error_code=local_model_unavailable | 21 ms |
| 16 | 检查 cn_private 规则结果 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/rule-runs/latest | 200 | 200，最近一次规则运行 rule_set_code=cn_private（PV-01～PV-07 覆盖率） | rule_set_code=cn_private | 20 ms |
| 17 | 审计私有资料未走云端模型 | （本地） | — | 任何私有资料都没有调用云端模型（失败码应为 local_model_unavailable 或流程失败） | 未发现云端调用（依据：上传批次状态 + vault_import 任务 error_code + 项目 degraded_level） | 0 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 流水行数 | 31 |
| 余额不连续行 | 1 |
| visit_record 事实数 | 0 |
| 最近规则集 | cn_private |
| 规则覆盖条目 | 7 |
| 项目 degraded_level | 1 |
| 本次上传任务错误码 | local_model_unavailable |

- 私有资料按 doc_type 分三个批次上传（契约要求一个批次一个 doc_type），互不影响。

## 流程 4：底稿导出（sac_ipo）

对流程 1 的项目导出 sac_ipo 底稿包 → 下载 → 校验 zip 结构与 manifest（目录编号、文件哈希）。

项目：`3d7ff5f4-9777-4a19-abc8-6b022e77d8d2`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 获取内置 sac_ipo 模板 | GET /templates?kind=sac_ipo | 200 | 200，至少一个 is_builtin=true、status=validated 的 sac_ipo 模板 | 1 个 sac_ipo 模板 | 10 ms |
| 2 | 逐条处理红旗与候选（复核人） | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/candidates | 200 | 所有 open 红旗确认或知悉、待定候选给出决定 | 200 total=0 items=0 | 52 ms |
| 3 | 复核完成（POST /review:complete） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/review:complete | 202 | 202，写入 target_type=project 的 complete_review 记录 | 202 status=reviewing | 127 ms |
| 4 | 组装 sac_ipo 底稿包（POST /exports） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/exports | 202 | 202，status=pending | export=7a3602ae-56a6-4a76-a1a2-4aa015cf2462 status=awaiting_approval | 5661 ms |
| 5 | 等待底稿包生成 | （本地） | — | awaiting_approval / approved | status=awaiting_approval（轮询 1 次） | 0 ms |
| 6 | 读取 manifest | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/exports/7a3602ae-56a6-4a76-a1a2-4aa015cf2462/manifest | 200 | 200，items/files/download_url 齐全 | items=29 files=17 | 37 ms |
| 7 | 下载并校验 manifest | （本地） | — | zip 可解压，manifest 文件哈希与目录编号一致 | FAIL：download（download） | 0 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 目录项统计 | {"failed": 0, "generated": 15, "manual_required": 14, "not_applicable": 0} |
| manifest_sha256 | f461faedbef78ebb50fc6cdcdefd6a402dea9cd8455d1f9d75bdcc6898cc2b0a |
| zip 字节数 | 0 |
| manifest 校验 | FAIL：download |

- 下载底稿包失败：RemoteProtocolError
- manifest 问题：download

## 失败清单

### F1 4-7 下载并校验 manifest

- **现象**：FAIL：download
- **HTTP 状态与错误码**：—
- **相关日志**：

```
[gateway] 2026-10-27 01:47:21.762 | INFO     | httpx._client:_send_single_request:1025 - HTTP Request: POST http://agent:8005/internal/agent/projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/exports "HTTP/1.1 202 Accepted"
[gateway] 2026-10-27 01:47:21.769 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:59276 - "POST /api/v1/projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/exports HTTP/1.1" 202
[gateway] 2026-10-27 01:47:21.795 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:59276 - "GET /api/v1/projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/exports/7a3602ae-56a6-4a76-a1a2-4aa015cf2462 HTTP/1.1" 200
[gateway] 2026-10-27 01:47:21.833 | INFO     | uvicorn.protocols.http.httptools_impl:send:482 - 172.25.0.1:59276 - "GET /api/v1/projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/exports/7a3602ae-56a6-4a76-a1a2-4aa015cf2462/manifest HTTP/1.1" 200
```
- **根因所在文件**：

> ⚠️ 失败清单缺字段：F1 缺少 http, root_cause
