# 真实数据验收（T94）

对本机**已经在运行**的 M2–M4 系统实跑四个验收流程，并把每一步的请求、HTTP 状态、关键字段、耗时、
预期/实际和失败根因写成 `docs/realdata-report.md`。

```bash
make up                                             # 或 make up PROFILES="core auth"
uv run python scripts/demo/seed.py                  # demo-broker / demo-ipo / demo-analyst / demo-reviewer
uv run python scripts/realdata/run_m2m4.py          # 约 5–15 分钟（取决于运行时长）
uv run --all-packages --frozen pytest tests/realdata/test_report.py
```

token 由脚本自动调用 `make -s dev-token` 生成（失败时直接用 `nexus_common.auth.make_dev_token`）。

## 四个流程

| # | 流程 | 做什么 |
|---|---|---|
| 1 | 北交所项目 | 搜索真实北交所在审发行人 → 建项目 → 发起运行 → 轮询到 `reviewing/partial/failed` → 文档数、事实数（verified 比例）、按规则统计红旗 |
| 2 | 港股项目 | 同上，交易所换成 hkex；额外检查 `hk_14a` / `hk_cornerstone` 是否运行 |
| 3 | 私有资料 | 上传合成流水（CSV）、合同（PDF）、走访记录（DOCX）→ 等待处理 → 流水标准化/确认映射、合同与走访事实、`cn_private` 规则；审计私有资料没有走云端模型 |
| 4 | 底稿导出 | 对流程 1 的项目导出 `sac_ipo` → 下载 zip → 校验 manifest（目录编号、文件哈希、额外/缺失文件） |

只走 gateway `/api/v1`，不直接读写数据库或对象存储。每个请求最多重试 3 次（429/5xx/传输错误），
最终仍失败时标记为「外部原因」。

## 产物

- `docs/realdata-report.md`：汇总表 + 每个流程的步骤表 + 观察数据 + 失败清单
  （每条失败都有现象、HTTP 状态/错误码、`docker logs nexus-<服务>-1 --since 30m` 的关键行、根因文件）。
- 失败清单缺字段时报告末尾会有 `⚠️ 失败清单缺字段` 提示；`tests/realdata/test_report.py::test_validate_failures_reports_missing_sections`
  守着这个约束。

## 代码结构

| 文件 | 内容 |
|---|---|
| `scripts/realdata/run_m2m4.py` | CLI、httpx 客户端、token、轮询、四个流程、docker 日志采集 |
| `scripts/realdata/report.py` | 纯函数：结果汇总、报告渲染、manifest 校验、事实/红旗统计、私有资料云端审计、失败清单校验 |
| `tests/realdata/test_report.py` | 上述纯函数的单测（不需要运行中的系统），含「正确/被篡改的 zip」「重试 3 次后外部原因」「私有资料调用云端模型视为失败」 |

`report.py` 不导入 httpx / docker / 数据库，单测可在任何环境跑。

## 常用参数

| 参数 | 说明 |
|---|---|
| `--flow 1 --flow 3` | 只跑指定流程（默认 1–4） |
| `--fallback-project-id <uuid>` | 流程 1 没有产出项目时，流程 3/4 使用的项目 |
| `--poll-timeout-minutes` | 流程 1/2 轮询项目状态的上限（默认 90） |
| `--private-timeout-minutes` | 流程 3 等待上传批次的上限（默认 10） |
| `--export-timeout-minutes` | 流程 4 等待底稿包的上限（默认 30） |
| `--poll-interval` | 轮询间隔秒数（默认 15） |
| `--no-logs` | 失败清单不采集 docker 日志 |
| `--environment-note "..."` | 运行环境说明（可重复），写进报告顶部 |
| `--run-note "..."` | 本次运行的额外说明 |

## 约定与注意

1. **合成资料每轮都会加一个本次运行的标记**：`scripts/synthetic/generate.py` 的 `seed` 不影响文件内容
   （同样参数的字节完全相同），而 Vault 按 sha256 复用 document。不改文件内容的话，第二次运行上传的
   批次会没有 `files`（见报告里的去重缺陷）。标记是格式安全的：CSV 改注释行、XLSX 加一个单独的工作表、
   DOCX 加一段、PDF 加一行文字，不影响植入的 PV-01～PV-07 模式。
2. 私有资料按 `doc_type` 分成三个批次上传（契约一次只能传一个 `doc_type`），互不影响。
3. 没有本地模型（vLLM，端口 8200）时，合同/走访的抽取应在排队前就 `LOCAL_MODEL_UNAVAILABLE`；
   脚本会读 `vault_import` 任务的 `error_code`，并单独审计「私有资料是否走了云端模型」。
4. 上传接口的 `202` 在 worker 抢跑时返回 `status=processing`（契约写的是 `open`），脚本两者都接受并在
   步骤备注里记录。
5. 报告是生成物，重新跑脚本会覆盖；不要手改。需要手工补充的背景信息用 `--environment-note`。
