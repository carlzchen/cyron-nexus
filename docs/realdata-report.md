# M2–M4 真实数据验收报告（T94）

本报告由 `python scripts/realdata/run_m2m4.py` 对本机运行中的系统实跑生成；所有请求都经 gateway `/api/v1`，没有直接读写数据库。

| 项目 | 值 |
|---|---|
| generated_at | 2026-10-31T13:48:20+00:00 |
| started_at | 2026-10-31T13:40:05+00:00 |
| base_url | http://127.0.0.1:8000/api/v1 |
| org | demo-broker / demo-ipo |
| git_commit | d206b2b |
| python | 3.12.14 |
| plugins | scripts/realdata/run_m2m4.py |
| gateway | /me 200；org=demo-broker；roles=['analyst'] |

## 汇总

| 流程 | 结果 | 步骤 | 通过 | 失败 | 阻塞 |
|---|---|---|---|---|---|
| 1 北交所项目 | 通过 | 9 | 9 | 0 | 0 |

合计 1 个流程、9 个步骤：通过 9、失败 0（其中外部原因 0）、阻塞 0。失败的根因汇总见文末「失败清单」。

## 流程 1：北交所项目

搜索一家真实 bse 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → 统计文档数、事实数与红旗。

项目：`3d7ff5f4-9777-4a19-abc8-6b022e77d8d2`

| # | 步骤 | 请求 | 状态 | 预期 | 实际 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | 搜索 bse 在审发行人（q=科技） | GET /issuers/search | 200 | 200，至少 1 家 bse 发行人 | 200，返回 10 家 | 827 ms |
| 2 | 选定发行人 | （本地） | — | 一家真实 bse 在审发行人 | 北京颖泰嘉和生物科技股份有限公司（GF2020040002，终止） | 0 ms |
| 3 | 建项目 | POST /projects | 409 PROJECT_EXISTS | 201，自动发起第 1 次运行 | PROJECT_EXISTS（a project for this issuer already exists） | 122 ms |
| 4 | 确认项目已落库 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2 | 200 | 200，scenario 与交易所一致，状态可推进 | scenario=cn_ipo status=partial | 125 ms |
| 5 | 发起运行（POST /runs） | POST /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/runs | 202 | 202（创建时已自动发起时 409 PIPELINE_RUNNING 也可接受；reviewing 中的已有项目先取消再发起） | 202 status=partial | 1904 ms |
| 6 | 轮询项目状态 | （本地） | — | 进入 reviewing / partial / failed | reviewing（轮询 33 次，run_no=12） | 0 ms |
| 7 | 读取文档清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/documents | 200 | 200，文档数 > 0 | 38 份文档（parsed=15） | 177 ms |
| 8 | 读取事实清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/facts | 200 | 200，事实数 > 0，verified 比例可计算 | 566 条事实，verified=555，fuzzy=0，unverified=11 | 38 ms |
| 9 | 读取红旗清单 | GET /projects/3d7ff5f4-9777-4a19-abc8-6b022e77d8d2/flags | 200 | 200，红旗可按规则统计 | 18 条红旗，涉及 17 条规则 | 104 ms |

观察数据：

| 指标 | 值 |
|---|---|
| 项目状态 | reviewing |
| degraded_level | 3 |
| completeness | complete |
| 文档数 | 38 |
| 已解析文档 | 15 |
| 解析失败文档 | 0 |
| 事实数 | 566 |
| verified 事实数 | 555 |
| verified 比例 | 98.06% |
| 红旗 CN-01 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-02 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-03 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-04 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-05 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-06 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-07 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-08 | total=1 hit=0 data_insufficient=1 open=0 |
| 红旗 CN-10 | total=2 hit=1 data_insufficient=1 open=1 |
| 红旗 CN-11 | total=1 hit=1 data_insufficient=0 open=1 |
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

## 失败清单

无失败项。
