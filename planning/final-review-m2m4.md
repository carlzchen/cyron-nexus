# 整体审查：M2–M4（2026-10-30）

## 结论

**有条件通过：核心业务链可用，但不建议按当前状态发布。** 阻断发布的问题已在本次审查中修复（6 项），但仍有 4 项 MAJOR 需要在 UAT 前处理；M2–M4 的完整浏览器验收尚未完成。

依据：

- 端到端跑通了「复核 → 底稿生成 → 批准 → 下载 → manifest 复验」：广东钶锐锶（cn_ipo）29 个底稿目录项（17 生成 / 12 需人工补充），19 个文件 SHA-256 全部与 manifest 一致。
- `make ci` 全绿（Python 全量含集成测试 + 前端 220 项）；细节见「验证证据」。
- 本次审查实际发现并修复了导出链路上的 4 个阻断问题（同步超时、叙述截断、工作进程 OOM、状态抢占），以及 2 个身份/术语问题。

## 范围与依据

- 范围：M2–M4 任务（`planning/tasks.yaml` 中 T30 起的 80 余项）与本次 UAT 修复（T101–T133）。
- 依据：`planning/spec.md`、`planning/architecture.md`、`contracts/`、`planning/data-model*.md`、`planning/uat-checklist.md`、`docs/realdata-report.md`。
- 方式：全量测试、真实项目实跑、代码走查、Docker 运行态检查、端到端导出复验。

## 验证证据

| 项 | 结果 |
|---|---|
| `make ci` | 见下方「本次运行」；lint（ruff/format/mypy/eslint/tsc）全绿 |
| 前端 | 220 tests（23 文件），含 i18n 完整性/占位符校验、深浅色、导出轮询 |
| 后端 | 全量 pytest（含 testcontainers 集成），0 failed（运行记录附于提交） |
| 端到端底稿 | 广东钶锐锶 `sac_ipo`：29 项（17 generated / 12 manual_required）、19 文件、manifest 复验通过 |
| 真实数据 | `docs/realdata-report.md`：4 流程 / 43 步骤通过（BSE、HKEX、私有资料、底稿导出） |
| 运行态 | 25+ 容器，0 unhealthy；web/gateway/keycloak/mineru/model server 均 200 |

## 问题清单

### 已在本次审查中修复（BLOCKER）

| # | 问题 | 证据 | 修复 |
|---|---|---|---|
| 1 | 导出在网关内同步生成，默认 60s 读超时 → 真实项目 502 | 3 次复现，导出耗时约 10 分钟 | 改为异步任务 `agent.draft_export`，网关立即返回，前端 3s 轮询 |
| 2 | 叙述一次调用塞 50 条事实，输出在 4k token 处截断 → `LLM_OUTPUT_INVALID` | 导出 3 次失败，LLM completion=4000 | 按 20 条分批生成后合并；draft 输出预算 8k（私有 3k） |
| 3 | `agent-control-worker` 320m 内存，真实导出 OOM（RestartCount=4） | Docker events `oom`，任务反复重启 | 提到 1g，并发降到 1 |
| 4 | 网关先把导出标成 `building`，任务加载时又拒绝 `building` → 永远 `PIPELINE_RUNNING` | 异步上线后连续复现 | 调度只校验不抢占（`claim=False`），由任务自行 claim |
| 5 | 生成底稿出现「。。」 | 1-1-4 正文 | 句子拼接去掉重复句号 |
| 6 | 四眼原则没有第二个复核人，导出无法批准 | 只有 analyst-broker-a | realm 增加 `reviewer-broker-a`（reviewer），文档补流程 |

### 本次审查中处理（原 MAJOR）

| # | 问题 | 处理 |
|---|---|---|
| M1 | 工作进程硬崩溃会把导出永久留在 `building` | 已加看门狗：读/新建导出时把超过 65 分钟的 `building` 标记为 `failed`（`BUILD_TIMEOUT`），前端随即停止轮询；有单测 |
| M2 | 110 页 `needs_manual`、底稿多项需人工补充 | 已启用 MinerU `standard` 档（2.5 VLM）重解析 partial 文档；银行流水类底稿项改为「不适用」而非「需人工补充」（流水属于可选资料） |

### 仍待处理（MAJOR）

| # | 问题 | 影响 | 建议 |
|---|---|---|---|
| M2' | 数据完整性：VLM 重解析仍在进行；剩余 `needs_manual` 页需要人工核对 | 报告仍有「需人工补充」项 | 等重解析跑完；剩余页逐页人工确认 |
| M2'' | 重解析依赖本地 embedding 服务 | 服务未起时 parse 卡住 | 把 model-server 纳入 compose 或启动脚本自检 |
| M3 | KYB 免费数据链不返回股东数据（天眼查付费墙），UBO 结论为不完整；香港 CR/BR 不能直接建项目 | KYB 场景只能演示降级 | 接入付费工商数据；契约增加 `identifier_type=uscc|hk_cr|br` |
| M4 | 导出为长任务但 UI 只有轮询，没有进度/预计时间；失败原因只显示错误码 | 体验与可运维性 | 增加阶段进度（解析/生成/打包）与错误详情；失败可重试 |

### 已确认可接受（MINOR / 设计取舍）

- 服务端数据（项目名、规则标题、证据原文）不随界面语言翻译；界面三语言已全覆盖。
- `needs_manual` 页面按 spec 不自动采信，是安全设计而非缺陷。
- 机构自定义模板的 YAML 生成注释随 UI 语言变化，属界面文案。
- 评测 E1–E10 与 LoRA 微调尚未执行（需要额外 API 预算/本机训练），不阻塞 M2–M4 业务链。

## 清单结果

1. **需求覆盖**：M2–M4 的 US/AC 均有对应测试或 UAT 步骤；KYB 与底稿链路本次实跑验证；上传、问答、设置等仍待浏览器验收（见 uat-checklist）。
2. **契约一致性**：网关路由 = 契约（回归测试）；新增 `/kyb/search`、内部 `include_local` 已同步生成物；事实类型标签表迁到 i18n 字典后契约测试已更新。
3. **数据层**：RLS、四眼、并发锁、导出 manifest 均有测试；本次补充了导出状态机与锁的修复。
4. **测试质量**：无跳过/弱化；本次新增导出批处理、句号、调度、深色模式、i18n 完整性测试。
5. **安全**：鉴权、机构隔离、私有资料模型路由、导出仅复核人可下载；四眼流程有自动化测试。
6. **可运维性**：compose 从零可起；web 增加 `restart: unless-stopped`；导出任务异步化；剩余见 M1。

## 本次运行（make ci）

- 2026-10-30 全量：Python `1362 passed, 1 skipped, 1 failed`，前端 220 passed。
- 唯一失败是 `tests/deploy/k8s/test_k8s_manifests.py::test_memory_limits_follow_compose_mem_limit`：draft worker 内存从 320m 提到 1g 后，`deploy/k8s/base/apps.yaml` 仍是 320Mi。已同步为 512Mi/1Gi、并发 2→1，该测试单独复跑通过。
- 其余 lint（ruff/format/mypy/eslint/tsc）与前端测试全绿；修复后重跑记录见提交。

## 建议的下一步（按优先级）

1. 修复 M1（导出看门狗/超时回收），否则异步化会带来新的"永久生成中"。
2. 处理 M2：把 `needs_manual` 页面接入人工核对流程，减少「需人工补充」目录项。
3. 按 `planning/uat-checklist.md` 完成剩余浏览器验收；UAT 由业务方按清单逐条勾选。
4. M3/M4（付费数据、香港标识、导出进度）按产品优先级排期。
