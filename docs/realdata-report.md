# M2–M4 真实数据验收报告（T94）

本报告由 `python scripts/realdata/run_m2m4.py` 对本机运行中的系统实跑生成；所有请求都经 gateway `/api/v1`，没有直接读写数据库。

| 项目 | 值 |
|---|---|
| generated_at | 2026-11-01T15:20:23+00:00 |
| started_at | 2026-11-01T14:55:47+00:00 |
| base_url | http://127.0.0.1:8000/api/v1 |
| org | demo-broker / demo-ipo |
| git_commit | c9229d5 |
| python | 3.12.14 |
| plugins | scripts/realdata/run_m2m4.py |
| gateway | /me 200；org=demo-broker；roles=['analyst'] |

## 汇总

| 流程 | 结果 | 步骤 | 通过 | 失败 | 阻塞 |
|---|---|---|---|---|---|
| 1 北交所项目 | 通过 | 9 | 9 | 0 | 0 |
| 4 底稿导出（sac_ipo） | 通过 | 8 | 8 | 0 | 0 |

合计 2 个流程、17 个步骤：通过 17、失败 0（其中外部原因 0）、阻塞 0。失败的根因汇总见文末「失败清单」。

## 流程 1：北交所项目

搜索一家真实 bse 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → 统计文档数、事实数与红旗。

项目：`3d7ff5f4-9777-4a19-abc8-6b022e77d8d2`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 搜索 bse 在审发行人（q=科技） | GET /issuers/search | 200 | 200，至少 1 家 bse 发行人 | 200，返回 10 家 | 320 ms |
| 2 | 选定发行人 | （本地） | — | 一家真实 bse 在审发行人 | 北京颖泰嘉和生物科技股份有限公司（GF2020040002，终止） | 0 ms |
| 3 | 建项目 | POST /projects | 409 PROJECT_EXISTS | 201，自动发起第 1 次运行 | PROJECT_EXISTS（a project for this issuer already exists） | 49 ms |
| 4 | 确认项目已落库 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2 | 200 | 200，scenario 与交易所一致，状态可推进 | scenario=cn_ipo status=partial | 62 ms |
| 5 | 发起运行（POST /runs） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/runs | 202 | 202（创建时已自动发起时 409 PIPELINE_RUNNING 也可接受；reviewing 中的已有项目先取消再发起） | 202 status=partial | 86 ms |
| 6 | 轮询项目状态 | （本地） | — | 进入 reviewing / partial / failed | reviewing（轮询 83 次，run_no=15） | 0 ms |
| 7 | 读取文档清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/documents | 200 | 200，文档数 > 0 | 38 份文档（parsed=15） | 77 ms |
| 8 | 读取事实清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/facts | 200 | 200，事实数 > 0，verified 比例可计算 | 483 条事实，verified=467，fuzzy=0，unverified=16 | 56 ms |
| 9 | 读取红旗清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/flags | 200 | 200，红旗可按规则统计 | 19 条红旗，涉及 17 条规则 | 42 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 项目状态 | reviewing |
| degraded_level | 3 |
| completeness | complete |
| 文档数 | 38 |
| 已解析文档 | 15 |
| 解析失败文档 | 0 |
| 事实数 | 483 |
| verified 事实数 | 467 |
| verified 比例 | 96.69% |
| 红旗 CN-01 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-02 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-03 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-04 | total=2 hit=1 data_insufficient=1 open=1 |
| 红旗 CN-05 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-06 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-07 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-08 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-10 | total=2 hit=1 data_insufficient=1 open=1 |
| 红旗 CN-11 | total=1 hit=1 data_insufficient=0 open=0 |
| 红旗 PV-01 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 PV-02 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 PV-03 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 PV-04 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 PV-05 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 PV-06 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 PV-07 | total=1 hit=0 data_insufficient=1 open=0 |
| 规则集 | cn_private 1.0.0 |
| 规则运行状态 | succeeded |
| 规则覆盖条目 | 7 |

## 流程 4：底稿导出（sac_ipo）

对流程 1 的项目导出 sac_ipo 底稿包 → 下载 → 校验 zip 结构与 manifest（目录编号、文件哈希）。

项目：`3d7ff5f4-9777-4a19-abc8-6b022e77d8d2`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 获取内置 sac_ipo 模板 | GET /templates?kind=sac_ipo | 200 | 200，至少一个 is_builtin=true、status=validated 的 sac_ipo 模板 | 1 个 sac_ipo 模板 | 11 ms |
| 2 | 逐条处理红旗与候选（复核人） | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/candidates | 200 | 所有 open 红旗确认或知悉、待定候选给出决定 | 200 total=0 items=0 | 42 ms |
| 3 | 复核完成（POST /review:complete） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/review:complete | 202 | 202，写入 target_type=project 的 complete_review 记录 | 202 status=reviewing | 103 ms |
| 4 | 组装 sac_ipo 底稿包（POST /exports） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/exports | 202 | 202，status=pending | export=5c21000f-f207-4ed8-b3e2-4b9ae94158ff status=pending | 61 ms |
| 5 | 等待底稿包生成 | （本地） | — | awaiting_approval / approved | status=awaiting_approval（轮询 16 次） | 0 ms |
| 6 | 复核人批准导出 | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/exports/5c21000f-f207-4ed8-b3e2-4b9ae94158ff:approve | 200 | 200 status=approved | 200 status=approved degraded_level=3 | 35 ms |
| 7 | 读取 manifest | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/exports/5c21000f-f207-4ed8-b3e2-4b9ae94158ff/manifest | 200 | 200，items/files/download_url 齐全 | items=29 files=26 | 34 ms |
| 8 | 下载并校验 manifest | （本地） | — | zip 可解压，manifest 文件哈希与目录编号一致 | OK（26 个文件，29 个目录项） | 0 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 目录项统计 | {"failed": 0, "generated": 24, "manual_required": 5, "not_applicable": 0} |
| manifest_sha256 | 7cfc09b23811d0ee9dd1476c4d116552c5d5a54b83348ecc7aea76e826bed484 |
| zip 字节数 | 910366 |
| manifest 校验 | OK（26 个文件，29 个目录项） |

## 失败清单

无失败项。
