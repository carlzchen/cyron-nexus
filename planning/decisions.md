# 决策目录

开发过程中遇到用户没有指定的问题时，Claude 先列方案、自己决定，再记录在这里，然后继续推进，不停下来询问。用户随时可以要求推翻某条决策。
设计阶段的决策见 `planning/spec.md` §26（D1–D17）和 `planning/architecture.md` §10（A1–A9）；评审意见的裁决见 `planning/review-board.md`。

格式：编号 · 日期 · 问题 · 方案 · 决定 · 理由 · 何时需要重新考虑

---

### X01 · 2026-10-25 · OpenCode v2 不支持 `opencode run --dir`
- 方案：A 降级到 OpenCode v1；B 改 pipe.py 用 `cwd=<worktree>` + `--standalone`
- 决定：B
- 理由：v1 已不维护；实测 `--standalone` 在 worktree 中正确执行 shell 和文件写入
- 重新考虑：OpenCode 再次改 CLI 时

### X02 · 2026-10-25 · T11 的 PR 净改动为空（实现被调度器自动提交删除）
- 方案：A 重新派发 T11；B 在分支上 `git revert` 删除提交，恢复实现
- 决定：B（强推被权限拦截，改用新增提交）
- 理由：实现已在历史中，恢复后本地 `make ci` 91 个测试通过，比重跑便宜
- 附带修复：门禁拒绝"无净改动"和"缺少测试文件"的分支

### X03 · 2026-10-25 · worker 的提交落在主仓库 main 上
- 方案：A 回退 main 历史并重新合并；B 校验内容一致后保留历史，加防护
- 决定：B
- 理由：逐任务对比 main 与最终分支的 owned_paths 全部一致，回退历史风险大于收益
- 防护：共享 pre-commit 钩子禁止在 main 提交（规划者用 `NEXUS_PLANNER_COMMIT=1`）；AGENTS.md 规则 0；pipe.py 派发时自动安装钩子
- 重新考虑：钩子被绕过或再次出现 main 上的 worker 提交

### X04 · 2026-10-25 · model_server 需要服务令牌但调用方不发送
- 方案：A model_server 去掉令牌校验；B 客户端为 model_server 发送令牌但不发送用户身份头
- 决定：B（新增 `TOKEN_ONLY_SERVICE_NAMES`，加回归测试）
- 理由：契约要求令牌；model_server 不需要知道调用者是谁，不传身份头更符合最小暴露

### X05 · 2026-10-25 · PR #33 与 main 冲突（同名测试文件被 main 上的原始提交先加入）
- 决定：把 main 合入任务分支，冲突文件保留任务分支的较新版本，`make ci`（336 个测试）通过后合并
- 理由：任务分支是 worker 最终版本；合并而非变基，避免强推

### X06 · 2026-10-25 · 合并策略
- 决定：squash merge + 删除远程分支，按依赖顺序合并（共享库先）
- 理由：main 历史每个任务一条提交，便于回溯；同波任务目录不重叠，顺序只影响冲突处理

### X07 · 2026-10-25 · T10 中捕获 `NotImplementedError` 的降级分支
- 决定：保留，不单独开任务清理
- 理由：T03、T05 合并后这些分支不会再被触发，属于无害的防御代码；第 4 波后整体清理时一并处理
- 重新考虑：最终审查（final review）时

### X08 · 2026-10-25 · 每波并行数
- 决定：3–5 之间按本波任务类型决定：多数任务要起容器做集成测试 → 3；一半 → 4；几乎都是纯单元/前端或任务数 ≤ 5 → 5；空闲内存不足 4 GB 时降一档
- 理由：每个 worker 门禁要跑 `make ci`，带容器时 16 GB 内存同时 3 个最稳
- 应用：第 2 波 3（要接数据库和容器）；第 3 波 4（4 个任务）

### X09 · 2026-10-25 · `begin()` 写入 run_no=0（第 2 波集成时发现的接缝 bug）
- 现象：12 个 PR 各自 CI 全绿，但合在一起后解析、图谱服务的集成测试失败：pipeline_tasks.run_no 违反 ≥1 约束
- 根因：规划者写的 `begin()` 桩函数签名漏了 run_no；T06 补成"不传时取 projects.current_run_no"，从未运行的项目为 0；T15/T18 照旧桩函数写，不传 run_no
- 方案：A 所有调用方补传 run_no；B 在 `begin()` 内把推断值下限设为 1
- 决定：B（只改一处），并加集成回归测试
- 流程改进：**每波合并前，把本波所有分支合到临时集成分支上跑一次完整 make ci**（写入 skill）

### X10 · 2026-10-25 · 第 2 波审查中的共性问题（在 main 上统一修）
- `Repository.list` 默认 `limit=100` 会静默截断（T19 红旗退役、T14 已采集判断）→ 默认不限制，分页调用方显式传 limit
- 契约要求的 TransientError 自动重试各任务都没实现 → Celery 基类 `NexusTask`：指数退避（10s 起、300s 封顶，次数取 contracts/tasks.yaml）
- 任务失败后 pipeline_tasks 停在 running → 基类 `on_failure` 按 celery_id 回写 failed / dead（重试耗尽）和 error_code
- 理由：同一问题出现在多个服务，改一处全部受益；各加回归测试

### X11 · 2026-10-25 · 第 2 波审查中推迟或驳回的意见
- 驳回：T16"幂等测试断言错误、make ci 必失败"——集成分支实测通过，属误报
- 推迟：公开文档的事实在不同机构间会重复抽取（extraction_runs 是机构表）；结果正确，只是多花 token → M2 改为平台级抽取记录
- 接受现状：无编号公司按"全称"合并（中国公司全称在工商登记中基本唯一）；与 data-model 原写法不同，记录在此
- 推迟：T15 印刷页码 offset=0 时为空、重解析不清理旧行；T13 clients 无单测（第 3 波路由测试覆盖）；T13 `_project_entity_ids` 一跳问题（第 3 波 graph 路由改为由 graph 服务校验归属）

### X12 · 2026-10-25 · 成本与速度（用户要求）
- 不再使用 DeepSeek V4 Pro（价格高）：worker 一律 DeepSeek Flash；PR 初审改用 Claude Haiku 子 agent；难任务第 3 次失败交给 Sonnet 子 agent；T20、T28 去掉 v4-pro
- 并行拆成两个旋钮：`--parallel`（worker 数，3–20，worker 主要等 API）与 `--gate-parallel`（门禁 make ci 数，默认 3，受 CPU/Docker 限制）；worker 开发中只跑自己的测试
- 第 3 波：parallel 4（只有 4 个任务）、gate-parallel 3
