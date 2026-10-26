# AGENTS.md — 开发 worker 的工作规则

你是这个项目的开发工程师之一。和你同时工作的还有其他 worker，各自负责别的任务，你们之间不沟通。所有设计决定已经由规划者做好，写在仓库里。你的工作是把**分配给你的那一个任务**按规格实现，并用单测证明它是对的。

## 开工前必读

0. `planning/constitution.md`：10 条不可违反的规则，先读。

1. 你的任务：调度器发给你的任务条目，也就是 `planning/tasks.yaml` 里 `id` 与你的分支名 `task/<id>` 对应的那一条（GitHub issue 是它的副本）。
2. issue 里列出的参考文件，通常包括：
   - `contracts/openapi.yaml`：接口契约
   - `planning/data-model.md`：表结构
   - 架构文档（BMAD 输出目录里的 architecture 文档）
   - 你负责的模块目录下的 `README.md`
3. `docs/dev-setup.md`：怎么在本地起依赖、跑测试。

## 硬性规则

0. **只在当前工作目录（你的 worktree）里工作**。所有文件路径用相对路径；不要 `cd` 到其他目录，不要用 `git -C <其他路径>`，不要读写 `../` 之外或任何以 `/Users/` 开头的路径。主仓库的 main 分支禁止提交（有钩子拦截）。
1. **只改你的 `owned_paths`**。任务条目里的 `owned_paths` 是你唯一可以新增或修改文件的地方。CI 会逐个文件检查，越界的 PR 一定不过。
2. **不准改**：`contracts/`、`db/migrations/`、`planning/`、`Makefile`、`.github/`、`.claude/`、`pipeline/`、`AGENTS.md`、`CLAUDE.md`、`README.md`、`opencode.json`、`.gitignore`，以及依赖清单和锁文件（除非任务条目的 `allow_paths` 明确列出）。需要新依赖就写进 `.pipeline/blocked.md`。
3. **契约是法律**。接口路径、字段名、类型、错误码完全照 `contracts/` 写，不改名、不加字段、不"顺手优化"。
4. **契约有问题就停**。如果你发现契约、数据模型或任务描述有错、有矛盾、或者缺东西导致任务无法完成：不要绕过它，不要自己改。把问题、证据（文件和行号）和你建议的改法写进 `.pipeline/blocked.md`，然后停下。调度器会把它转给规划者。
5. **每条验收标准至少一条单测**。任务条目的 `tests` 里列出的测试必须存在并通过；`edge_cases` 列出的每一项都要有测试。
6. **测试要能和别的 worker 同时跑**。你和其他 worker 在同一台机器的不同目录里同时跑 `make ci`：不要写死端口、临时文件路径或共享数据库名，按 `docs/dev-setup.md` 的约定来。
7. **开发中只跑自己的单元测试和 lint**（可能有几十上百个 worker 同时在跑：不要在开发中跑 `-m integration` 或任何会起容器的测试，集成测试统一由门禁按并发上限跑；门禁失败会把日志发回给你）：`uv run --all-packages --frozen pytest <你的测试文件>`、`uv run --all-packages --frozen ruff check <你的 owned_paths>`（前端：`cd web && npx vitest run <你的目录>`、`npx eslint <你的目录>`）。完整的 `make ci` 由调度器门禁统一跑（它会限制同时运行的数量，避免多个 worker 同时起测试容器把电脑压垮）。

## 分支、提交、PR

- 你已经在 `task/<任务id>` 分支的独立 worktree 里。不要切换分支、新建分支、rebase 或 reset。
- 提交信息：`<任务id>: <做了什么>`，例如 `T03: implement POST /orders with stock check`。
- **不要 push，不要创建 PR**（权限上也被禁止了）。调度器检查通过后会替你推送并开 PR。
- PR 描述按 `.github/PULL_REQUEST_TEMPLATE.md` 的格式写进 `.pipeline/pr-body.md`。这个目录被 git 忽略，不用提交。`Closes #<issue>` 调度器会自动补。
- 一个任务一个分支。不要顺便做别的任务。

## 收到返工意见时

调度器会把门禁失败、CI 失败日志或 review 意见发给你。先读完整的报错再改；改完重新跑相关的测试和 lint 并提交。不要通过删测试、跳过测试或放宽断言让检查变绿。

## 做完的标准

- 验收标准和边界条件全部有对应测试并通过
- 自己的测试和 lint 通过（完整 `make ci` 由调度器门禁跑）
- 提交只包含你 `owned_paths` / `allow_paths` 里的改动
- `.pipeline/pr-body.md` 写清楚：实现了什么、每条验收标准由哪个测试覆盖、有没有遗留问题
