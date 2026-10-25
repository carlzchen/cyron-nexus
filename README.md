# agent-pipeline

一套"像软件公司一样分工"的多 agent 开发流水线：

- **Claude**（Claude Code）做前面的指导性工作：需求访谈、数据库设计、架构与接口契约、评审委员会、拆任务；最后做整体审查。
- **DeepSeek V4.1 Flash**（通过 OpenCode）做具体开发：每个任务一个 worker，各自在独立的 git worktree 和分支里写代码和单测。
- **`pipeline/pipe.py`** 负责并行调度：开 worktree、同时跑多个 worker、本地门禁（目录所有权 + `make ci`）不过就把问题送回同一个 worker 返工，过了才推送、开 PR；CI 失败或有 review 意见时也能自动送回去修。
- **BMAD Method** 提供需求 → PRD → 架构这条规划链上的 agent。

本仓库是模板，不绑定任何具体项目。每个新项目复制一份开始。

```
需求访谈 → 数据模型 → 架构+API契约 → 评审委员会 → 拆任务               ← Claude
                                                    ↓ GitHub issues
          pipe.py dispatch：worker A / B / C 并行（各自 worktree + 分支）  ← DeepSeek
              ↓ 本地门禁：只改自己的目录？make ci 绿？不过 → 送回返工
                                                    ↓ 推送 + PR
                       CI 门禁（单测 / lint / 目录所有权）→ 失败送回返工    ← 自动
                                                    ↓ 你合并
                         UAT（你当用户）→ 不满意 → Claude 追加任务 → 再派发
                                                    ↓
                     Claude 整体审查 → 上线（迁移先跑 staging，你确认）
```

---

## 一次性准备（Mac）

```bash
bash pipeline/setup-mac.sh        # 检查缺什么，并告诉你怎么装
```

| 工具 | 用途 | 安装 |
|---|---|---|
| git、make | 分支、worktree、跑测试 | `xcode-select --install` |
| GitHub CLI `gh` | issue、PR、CI 日志 | `brew install gh` 然后 `gh auth login` |
| Node.js、uv | OpenCode、BMAD、运行 `pipe.py` | `brew install node uv` |
| Claude Code `claude` | Claude 规划和审查 | 按 Anthropic 官方说明安装，用你的 Claude 账号登录 |
| OpenCode `opencode` | DeepSeek worker | `npm install -g opencode-ai` |

### 1. 把 DeepSeek key 交给 OpenCode

```bash
opencode auth login               # 选 DeepSeek，粘贴 API key
```

key 存在 `~/.local/share/opencode/auth.json`，**不进仓库**。不要把 key 写进任何项目文件。

`opencode.json` 已经配好：

- 模型 `deepseek/deepseek-flash`，即 DeepSeek V4.1 Flash（官方 API 当前推荐的 Flash 名字；旧名 `deepseek-v4-flash` 也会被转到同一个模型）。想换 V4 Pro 就把 `model` 改成 `deepseek/deepseek-v4-pro`，或派发时加 `--model deepseek/deepseek-v4-pro`。
- 权限：worker 可以随意读写文件、跑命令，但被禁止 `git push`、切分支、`reset --hard`、`rebase`、调用 `gh`、`sudo`、写项目目录以外的地方。推送和开 PR 只由调度器做。

确认能连通：

```bash
uv run pipeline/pipe.py doctor --ping
```

### 2. 在项目里装 BMAD

```bash
npx bmad-method install           # 稳定版 v6.12，IDE 选 Claude Code
```

### 3. 建 GitHub 仓库

```bash
git init -b main && git add -A && git commit -m "init from agent-pipeline"
gh repo create <项目名> --private --source . --push
```

建议在 GitHub 上给 main 开分支保护：必须通过 `ci` 才能合并。

---

## 每个项目的流程

> 每个阶段的详细规则在 `CLAUDE.md` 和 `.claude/skills/`，Claude 会照着做。你负责开口、拍板、合并。

### 阶段 1–5：Claude 规划（在仓库根目录运行 `claude`）

| 阶段 | 你对 Claude 说 | 产出 |
|---|---|---|
| 1 需求 | "我要做 xxx，开始需求访谈" | BMAD 的 brief、PRD（user story、验收标准、use case、不做清单） |
| 2 数据模型 | `/pipeline-data-model` | `planning/data-model.md`（ER 图、表类型、字段、主外键、索引、并发方案）+ `db/migrations/0001_*.sql` |
| 3 架构 + 契约 | "做架构和接口契约" | 架构文档、`contracts/openapi.yaml`、共享类型、目录骨架、填好的 `Makefile` 和 CI |
| 4 评审委员会 | `/pipeline-review-board` | `planning/review-board.md`（7 个独立评审角色，BLOCKER 必须改完） |
| 5 拆任务 | `/pipeline-task-split` | `planning/tasks.yaml`、`planning/uat-checklist.md` |

每个阶段结束 Claude 会停下来等你确认。阶段 5 之后：

```bash
uv run pipeline/pipe.py validate          # 依赖、目录重叠、受保护路径
git add -A && git commit -m "plan: v1" && git push origin main
uv run pipeline/pipe.py issues            # 每个任务一个 GitHub issue
```

**契约、迁移、骨架、Makefile 必须在派发之前推到 main**。派发脚本会检查，没推就拒绝派发。

### 阶段 6：DeepSeek 并行开发

任务按依赖分成波次（wave）。同一个 wave 里的任务互不依赖、目录不重叠，可以同时跑。

```bash
uv run pipeline/pipe.py dispatch --wave 1 --dry-run     # 先看要派哪些任务、提示词长什么样
uv run pipeline/pipe.py dispatch --wave 1 --wait-ci     # 正式派发，开 PR 后等 CI
```

每个任务发生的事：

1. 在 `../<仓库名>.worktrees/<任务id>` 开 worktree，分支 `task/<任务id>`，基于 `origin/main`。
2. OpenCode + DeepSeek 拿到任务条目开工，写代码、写测试、提交。
3. **本地门禁**：只改了自己 `owned_paths` 里的文件吗？`make ci` 过了吗？不过就把具体问题发回同一个会话返工（默认最多 2 轮）。
4. 通过后推送、开 PR（自动带 `Closes #issue`）。
5. 加了 `--wait-ci` 时等 GitHub CI；失败就把失败日志发回 worker 修，再推送（默认最多 2 轮）。

worker 发现契约有问题时不会硬写：它会停下，问题自动贴到 issue 上并打 `blocked` 标签。你把问题带回 Claude，Claude 改契约推到 main 后，删掉那个 worktree 里的 `.pipeline/blocked.md`，再 `dispatch --only <任务id>`。

常用命令：

```bash
uv run pipeline/pipe.py status                    # 每个任务的 issue / PR / CI / 本地结果，以及每波合并进度
uv run pipeline/pipe.py fix T03                   # 把 PR 上的 CI 失败和你的 review 意见送回 worker 修
uv run pipeline/pipe.py dispatch --only T03       # 重跑一个任务（接着上次的会话）
uv run pipeline/pipe.py dispatch --only T03 --restart   # 丢掉重来
uv run pipeline/pipe.py cleanup                   # 删掉已合并任务的 worktree
```

worker 的完整输出在 `.pipeline/logs/<任务id>.log`（可以 `tail -f` 看它在干什么）。

CI 全绿的 PR 由你合并。一个 wave 全部合完（`status` 会提示"可以派下一波"），再派下一个：

```bash
uv run pipeline/pipe.py dispatch --wave 2 --wait-ci
```

### 阶段 7：UAT

全部合完后在 main 上把系统跑起来，按 `planning/uat-checklist.md` 逐条验收，这一步你本人当用户。不满足的地方回到 Claude 说"UAT 没过的有这些：……"，Claude 用变更模式追加新任务（新的 wave），再走阶段 6。

### 阶段 8：Claude 整体审查

在 Claude Code 里 `/pipeline-final-review`。结论写进 `planning/final-review.md`；需要改的同样变成新任务派给 DeepSeek。

### 阶段 9：上线

按 `docs/release-checklist.md` 走。迁移先在 staging 的数据副本上跑通、能回滚；生产上线由你确认，不交给 agent。

---

## 角色和权限

| 环节 | 谁 | 能改哪里 |
|---|---|---|
| 需求、数据模型、架构、契约、评审、拆任务、整体审查 | Claude | `planning/`、`contracts/`、`db/migrations/`、骨架、`Makefile`、CI、`docs/` |
| 业务代码和单测 | DeepSeek worker | 只能改自己任务的 `owned_paths` / `allow_paths`，只能提交，不能推送 |
| 推送、开 PR、返工调度 | `pipe.py` | 任务分支 |
| 合并、UAT、上线确认 | 你 | 全部 |

越界有三道检查：本地门禁（推送前）、CI 的 `owned-paths` 任务（从 main 读检查脚本和 `tasks.yaml`，worker 在分支里改它们没用）、你合并前看 PR 的 Files changed。

## 目录

```
CLAUDE.md                  Claude 的阶段流程和规则
AGENTS.md                  DeepSeek worker 的规则（OpenCode 自动读取）
opencode.json              DeepSeek 模型和 worker 权限
Makefile                   test / lint / ci，阶段 3 由 Claude 填
.claude/skills/            pipeline-data-model / review-board / task-split / final-review
planning/                  规划产物（tasks.yaml、评审记录、UAT 清单、审查报告）
contracts/                 API 契约——只有 Claude 能改
db/migrations/             迁移脚本——只有 Claude 能改，永远新增不修改
pipeline/pipe.py           调度器
pipeline/tasks.example.yaml   tasks.yaml 格式示例
.github/workflows/ci.yml   PR 门禁
docs/release-checklist.md  上线检查单
.pipeline/                 本机状态和 worker 日志（不进 git）
```

## 常见问题

**并行几个合适？** 默认 3（`--parallel`）。瓶颈通常不是 DeepSeek，而是你的 Mac 同时跑几份 `make ci`。测试需要数据库的项目，Claude 会在阶段 3 保证测试能并行跑。

**两个任务都要改同一个文件**：说明拆分有问题，`validate` 会报错。回到 Claude 重新拆：合并成一个任务，或把共享部分提前放进骨架/契约。

**DeepSeek 一直改不好**：看 `.pipeline/logs/<id>.log` 和 worktree 里的代码。通常是任务描述不够具体，回 Claude 补充说明，然后 `dispatch --only <id> --restart`。也可以对这一个任务换更强的模型：`--model deepseek/deepseek-v4-pro`。

**想要可视化面板**：可以另外装 Agent Orchestrator（github.com/AgentWrapper/agent-orchestrator）看 worktree 和 PR，但派发以 `pipe.py` 为准。
