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
- 2026-10-25 已清理：graph、parse_worker 中 4 处 NotImplementedError 降级分支删除，token 计数直接用 nexus_common.llm.count_tokens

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
- 推迟：~~T15 印刷页码 offset=0 时为空、重解析不清理旧行~~（10-25 已修：offset 用 None 表示无法识别；重解析软删除多出的旧行）；T13 clients 无单测（第 3 波路由测试覆盖）；T13 `_project_entity_ids` 一跳问题（第 3 波 graph 路由改为由 graph 服务校验归属）

### X12 · 2026-10-25 · 成本与速度（用户要求）
- 不再使用 DeepSeek V4 Pro（价格高）：worker 一律 DeepSeek Flash；PR 初审改用 Claude Haiku 子 agent；难任务第 3 次失败交给 Sonnet 子 agent；T20、T28 去掉 v4-pro
- 并行拆成两个旋钮：`--parallel`（worker 数，3–20，worker 主要等 API）与 `--gate-parallel`（门禁 make ci 数，默认 3，受 CPU/Docker 限制）；worker 开发中只跑自己的测试
- 第 3 波：parallel 4（只有 4 个任务）、gate-parallel 3

### X13 · 2026-10-25 · 第 3 波审查（Haiku 初审 + Claude 复核权限）
- 共性（在 main 上修）：`nexus_common.errors.ErrorCode` 补齐契约里 7 个码（各任务原先用 `type: ignore` 绕过），加"枚举 = 契约"回归测试；状态机加 `reviewing → partial`（复核等待中的项目可以被取消）
- 退回 worker 修：T20 双击 review:complete 重复派发 resume、取消检查放在状态转移之前；T21 complete_review 缺四眼校验、创建项目时用 agent 返回值覆盖状态、cancel 绕过状态机；T22 listFacts 的 document_id/entity_id 未校验归属、补越权和私有页图测试；T23 证据按 fact_id 读取未限定项目、dismiss 不重跑规则、补 analyst 自审测试
- T23 确认候选后重跑规则失败：决定"决策已保存 + 返回 502 UPSTREAM_UNAVAILABLE"，对已确认候选再次 confirm 不报 409，而是只重跑规则（幂等重试）。理由：复核记录是事实，不能因为下游失败回滚；用户重试即可同步红旗
- 驳回：T20 begin 的 step 元数据（契约 contracts/tasks.yaml 规定 agent 任务 step=rules，表的 CHECK 也没有 agent 步骤）。推迟：T21 start_run 失败后的补偿（可经 startRun 恢复）、T23 alt_paths（M1 不做，计划注明）

### X14 · 2026-10-25 · listFacts 的 document_id / entity_id 过滤（更正 X13 的一条审查意见）
- 现象：X13 让 T22 对这两个查询参数做 load_in_project 并返回 404；验收映射检查发现这与 T22 AC2（"实体只出现在其他项目 → 返回空列表"）和契约（listFacts 的 404 只有 PROJECT_NOT_FOUND）冲突
- 决定：按 spec 恢复为空列表。它们是过滤条件不是子资源，查询本身已限定在本项目文档内，不会泄露数据；路径里的子资源（documents/{id}、edges/{key}）仍然 404
- 流程教训：审查意见写给 worker 前先对照该任务的验收条件，审查者自己也会与 spec 冲突

### X15 · 2026-10-26 · 最终审查：第一次从零 `make up`
- 发现并在 main 修复（规划者拥有的文件）：
  - MinIO 官方镜像已不在 Docker Hub 发布（pull 被拒）→ compose 改用 `pgsty/minio`（测试早已在用）
  - 项目自建镜像 `nexus/*:dev` 会被 compose 尝试从 Docker Hub 拉取 → `pull_policy: never`
  - bootstrap 按 `;` 切分 .cypher 时没先去掉注释，注释里的分号导致 Neo4j 语法错误 → 先去注释再切分，加回归测试
  - gateway `/openapi.json` 500（RequestIdJSONResponse 的 `__init__` 没有 status_code 默认值）→ 显式签名；契约的 `/api/v1/healthz` 补上；加"路由 = 契约"测试
  - 迁移缺少 down/up 往返测试 → 补上（独立容器）
- 退回 worker（新任务 T29，第 5 波）：SSE/SZSE 采集器字段名与真实接口不符。根因是规划阶段的接口样本是按第三方仓库描述手写的合成数据，CI 全绿但连真实接口就 502。已从交易所录制真实响应作为唯一依据
- SSE currStatus 数字含义来自数量分布推断（5≈注册生效、8≈终止、7≈中止），UAT 时核对
- 流程教训：外部接口的测试样本必须是**录制的真实响应**，规划阶段就要录；合成样本只用于负例

### X16 · 2026-10-26 · ON CONFLICT 的部分唯一索引谓词必须是字面量
- 现象：第一个真实项目（深交所 1004348，21 个文件）采集失败："no unique or exclusion constraint matching the ON CONFLICT specification"；CI、e2e 全绿
- 根因：`index_where=Model.is_deleted == 0` 被编译成 `WHERE is_deleted = $7`。同一连接上执行约 11 次后（psycopg 5 次后改用服务端预编译 + Postgres 再 5 次后切到通用计划），通用计划无法用参数推断出 `WHERE is_deleted = 0` 的部分唯一索引。测试和演示数据都只有几个文件，到不了这个次数
- 决定：`Repository.upsert` 统一把谓词编译成字面量 SQL（一处修复覆盖 ingest、rules、gateway、auth 的全部 upsert）；回归测试同一连接执行 30 次
- 流程教训：最终审查必须用真实规模的数据跑一次（不是只跑合成样本），已写入 skill

### X17 · 2026-10-26 · 抽取降本：按批调用 + 只抽最新版招股书（用户要求）
- 基线问题（真实项目 1004348 实测）：`plan_extraction_chunks` 让每张表独占一个切片、且不跨章节合并，一版招股书约 760 个切片（中位数约 230 token），每个切片一次 LLM 调用，大部分调用返回空事实；4 版招股书几乎相同，却都全量抽取
- 决定：
  - 同一事实类型的连续切片打包成一次调用：上限 4,000 输入 token 或 16 个切片（`routes.yaml` 的 `batch_input_tokens` / `batch_max_slices`）；输出上限调到 8,000。输出被截断或无效时对半拆开重试，单个切片仍然无效才报错
  - 输出格式不变（每条事实自带页码和原文引文），按引文定位所属切片；提示词升到 v2，说明输入是切片列表
  - 招股书只抽取最新一版（发布日期最新，同日按 注册稿 > 上会稿 > 申报稿），旧版照常解析、可检索，但不抽取；实体消解、图谱、规则都只用最新版的事实（`nexus_common.documents`）
  - 同一文档、同一事实类型被重新抽取后，旧事实软删除（否则 v1、v2 事实会重复计数）
- 不做：问询回复是不同轮次，不算版本，全部保留；保荐书、法律意见书等其他文档的多个版本暂不去重（用户只要求招股书，可作为下一步）
- 已知限制：私有资料走本地模型时（M3），本地模型预算 3,000 token，批量上限应取两者较小值——M3 接入时处理

### X18 · 2026-10-26 · 基线真实运行暴露的数据质量问题
- **表格数值被破坏**：PyMuPDF `Table.extract()` 在真实招股书上把单元格里的标点全部挪到末尾（`1,500.00` → `150000 , .`，`100.00%` → `10000 .`），表格里的金额、持股比例全错。改为按单元格 bbox 裁剪取文本（阅读顺序正确），没有单元格几何信息时才用 `extract()`。已解析的文档需要重新解析才能修正
- **表格引文永远校验不过**：页面文本有意去掉了表格区域（表格存在 doc_tables），而切片里的表格是 `单元格 | 单元格` 格式，所以表格事实全部 unverified、不参与规则。基线 4,034 条事实里 89% 是 unverified。校验窗口改为"页面文本 + 本页表格文本（与切片同一序列化格式）"
- **实体消解失败**：两个消解键合并到同一个已有实体，生成了"自己和自己"的疑似同一人候选，违反 `entity_a_id < entity_b_id`，消解任务整体失败、项目停在 partial。跳过这种候选
- **单元测试读到了开发环境**：设置会读仓库根目录的 `.env`（含真实 DeepSeek key），默认 Redis 是 compose 的 Redis（真实 parse-worker 打开的 MinerU 熔断器状态泄漏进测试）。根 conftest 固定指向不可达的 Redis、清空密钥、强制 FakeLLM
- **Redis 不可用时熔断器构造就抛异常**，导致上游（MinerU）根本不被调用。改为退化到进程内状态并告警
