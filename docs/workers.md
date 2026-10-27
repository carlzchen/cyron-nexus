# worker 的运行方式：opencode 与 Claude Code 两种外壳

`pipeline/pipe.py` 把每个任务派进自己的 git worktree，再由一个 agent 外壳（runner）在里面读任务、改代码、提交。外壳有两种：

| 外壳 | `--runner` 取值 | 说明 |
|---|---|---|
| OpenCode | `--runner opencode` | 默认。调用 `opencode` 二进制，模型名用 `provider/model` 形式（默认 `deepseek/deepseek-flash`）。 |
| Claude Code | `--runner claude` | 用 Claude Code 调 DeepSeek 的 Anthropic 兼容接口（`https://api.deepseek.com/anthropic`）。 |

选择顺序：命令行 `--runner` → 环境变量 `PIPELINE_RUNNER` → `opencode`。`dispatch` 和 `fix` 两个子命令都接受这个参数。

下面的命令都在仓库主目录执行（`pipe.py` 会自己定位主目录和各任务的 worktree），不要在某个 worktree 里跑。

## 启动命令

```bash
# 默认 opencode，派发整个波次
uv run pipeline/pipe.py dispatch --wave 12

# Claude Code 外壳，派发同一批任务，开 PR 后等 CI
uv run pipeline/pipe.py dispatch --wave 12 --runner claude --parallel 6 --wait-ci

# 只补一个任务；或者把 PR 上失败的 CI / review 意见送回同一个 worker
uv run pipeline/pipe.py dispatch --only T42 --runner claude
uv run pipeline/pipe.py fix T42 --runner claude

# 费用统计（见“费用统计”一节）
uv run pipeline/pipe.py cost --by-day
```

`dispatch` 的常用选项：`--parallel`（同时跑几个 worker，默认 3）、`--gate-parallel`（同时跑几个 `make ci` 门禁，默认 3）、`--max-rounds`（本地门禁不过时最多返工几轮，默认 2）、`--ci-rounds`（CI 失败最多返工几轮，默认 2）、`--timeout`（单次 worker 超时，分钟，默认 45）、`--restart`（丢掉 worktree 和会话从头来）。只想在本地试跑、不推送不开 PR 时加 `--no-pr`。

每次调用的完整提示词和输出追加到 `.pipeline/logs/<任务id>.log`；每个任务的会话、issue、PR 号记在 `.pipeline/state.json`（两者都不进 git）。

## 两种外壳实际执行什么

两种外壳的相同点：工作目录都是任务自己的 worktree；提示词都是 `build_prompt` 生成的任务条目（yaml 原文 + 规则）；worker 自己提交（如果它漏了提交，门禁会用任务 id 补一笔），不 push、不切分支。

- **opencode（默认）**：在 worktree 里运行 `opencode run`。它用 standalone 模式起一个以当前 worktree 为根目录的私有服务（v2 去掉了 dir 参数），用 `-m <模型>` 指定模型，输出 JSON，并在自动批准模式下运行（`Ctx.auto`，默认开）。返工轮用 `-s <session>` 续接会话。
- **claude（Claude Code）**：在 worktree 里运行 `claude -p`（非交互 print 模式），输出 stream-json 并带 verbose，用 `--model <模型>` 指定模型，权限模式为 `bypassPermissions`，MCP 配置收紧为空（不加载调用者机器上的 MCP server），并通过追加系统提示词传入 `CLAUDE_WORKER_PROMPT`。返工轮把 session id 作为 resume 参数传回。

## 每个 worker 独立的配置 / 数据目录

每个 worktree 下都有一个不进 git 的 `.pipeline/`，两种外壳各自在这里放 worker 私有状态：

- **opencode**：有 DeepSeek key 时把 `XDG_DATA_HOME` 设为 `<worktree>/.pipeline/opencode-data`。**原因**：opencode 默认把所有会话写进 `~/.local/share/opencode/opencode.db`（SQLite）；多个 worker 同时启动时会一起卡在 “cli starting”（2026-10-26 实测）。各自一个数据目录后各写各的，不再互相阻塞。同时把 `UV_PYTHON_INSTALL_DIR` / `UV_TOOL_DIR` 指回真实 home 下的 uv 目录，避免每个 worker 重复下载 Python 和工具。
- **claude**：把 `CLAUDE_CONFIG_DIR` 设为 `<worktree>/.pipeline/claude-config`，每个 worker 一个配置目录，不共享会话状态。继承来的 `CLAUDE*` / `ANTHROPIC*` 环境变量会被全部丢弃（防止 worker 拿到规划者自己的凭据或嵌套会话标记），然后重新设置成指向 DeepSeek。

两者都会设 `UV_PYTHON_INSTALL_DIR` / `UV_TOOL_DIR` 到真实 home 下的 uv 目录。

## key 从哪里来

`_deepseek_key` 的顺序固定：

1. 环境变量 `DEEPSEEK_API_KEY`；
2. 主目录 `.env` 里以 `NEXUS_DEEPSEEK_API_KEY=` 开头的那一行。

两者都没有时：

- `--runner claude` 直接退出并提示设置 `DEEPSEEK_API_KEY` 或 `.env` 里的 `NEXUS_DEEPSEEK_API_KEY`——Claude Code 必须拿到 key 才能连 DeepSeek。
- `--runner opencode` 不做隔离，原样使用继承的环境和 opencode 共享的登录存储。**这适合一次只跑一个 worker**；并行派发前务必配好 key，否则又会回到共享 SQLite 的老问题。

`--runner claude` 的环境变量最终是：`ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic`、`ANTHROPIC_API_KEY=<key>`，以及 `ANTHROPIC_MODEL`、`ANTHROPIC_SMALL_FAST_MODEL`、`ANTHROPIC_DEFAULT_OPUS_MODEL`、`ANTHROPIC_DEFAULT_SONNET_MODEL`、`ANTHROPIC_DEFAULT_HAIKU_MODEL` 全部设成映射后的同一个 DeepSeek 模型名；再加 `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`、`DISABLE_AUTOUPDATER=1`、`DISABLE_TELEMETRY=1`。

## 模型名映射（绝不能让 claude-opus 名字传给 DeepSeek）

模型来源：

1. `--model` 或环境变量 `PIPELINE_MODEL` 强制指定；
2. 否则看 `tasks.yaml` 里该任务的 `model:`；
3. 否则读 `opencode.json` 的 `model`，没有就用 `DEFAULT_MODEL`（`deepseek/deepseek-flash`）。

送给 worker 之前，模型名统一经过 `deepseek_model_name`：取 `/` 之后的最后一段；如果结果不以 `deepseek` 开头，一律替换成 `deepseek-flash`。

**为什么**：Claude Code 有时会请求 `claude-opus` 之类的模型名。DeepSeek 会把不认识的 claude 名字映射到 `deepseek-v4-pro`（贵得多），所以绝不能把 claude-opus 名字传给 DeepSeek。这个函数是最后一道保险：无论上游配置写了什么，非 DeepSeek 名字都只会落到 `deepseek-flash`。

`cost` 子命令用同样的规则归类价格：模型名里含 `pro` 按 `deepseek-v4-pro` 计价，否则按 `deepseek-flash`。

## CLAUDE.md 与 AGENTS.md 的角色区别

- `CLAUDE.md`：**规划者 / 审查者**的规则（Claude 在主目录做需求、契约、拆任务、整体审查时用）。
- `AGENTS.md`：**开发 worker** 的规则（只改 owned_paths、只跑自己的测试、用任务 id 提交、不 push 不切分支）。

opencode 外壳靠任务提示词第一句就让 worker 读 `AGENTS.md`。Claude Code 外壳有个额外问题：它会自动加载仓库根的 `CLAUDE.md`，而那里写的是规划者角色。为了不让 worker 按规划者的角色行事，claude 外壳把 `CLAUDE_WORKER_PROMPT` 追加进系统提示词，明确告诉它：

> 你是 `pipeline/pipe.py` 启动的 DeepSeek worker，不是规划者；忽略 `CLAUDE.md` 里的规划者角色，规则以 `AGENTS.md` 为准；只在当前 worktree 里用相对路径工作，只改任务的 owned_paths，用任务 id 提交，不 push、不切分支。

## 会话续接（返工轮）

1. 每次 worker 调用的输出都会被解析出 session id：先找 JSON 里的 `sessionID` / `sessionId` / `session_id`，找不到再匹配形如 `ses_` 的 id。
2. session id 按任务存进 `.pipeline/state.json`。
3. 第一轮没有 session：发 `build_prompt` 生成的完整任务条目。
4. 本地门禁不过：`render_feedback` 把问题清单发回**同一个 session**，worker 保留上一轮的上下文直接改。最多返工 `--max-rounds` 轮（默认 2）。
5. 如果解析不到 session，返工消息前面会重新拼上完整任务条目，相当于新开一个会话。
6. `--restart` 会删掉 worktree、分支和 session，从头开始；不加时，已有 session 的任务在 `dispatch` 里会先检查当前结果，不重发首轮提示词。
7. 开了 PR 之后 CI 失败：`--wait-ci` 或 `fix` 会把失败的 CI 日志和新的 review 意见送回 worker，最多 `--ci-rounds` 轮（默认 2）。

## 费用统计：`pipe cost --by-day`

`cost` 读取 `.pipeline/logs/<任务id>.log`，两种外壳的日志格式不同，但都会被解析成同一组 token 数：

- **opencode**：日志里每行一个 JSON 事件，取包含 `"step_finish"` 的行；token 在 `part.tokens` 里（`input`、`output`、`reasoning`、`cache.read`），时间戳用事件自己的 `timestamp`。
- **claude**：每次调用结束有一行以 `{"type":"result"` 开头的 JSON；`usage.input_tokens` 加上 `usage.cache_creation_input_tokens` 记为输入，`usage.output_tokens` 记为输出，`usage.cache_read_input_tokens` 记为缓存命中。这一行没有时间戳，所以用同一次调用上方 `===== 日期 时间 session=... runner=...` 头部的本地时间。

计价用 `DEEPSEEK_PRICES_CNY`（DeepSeek 人民币标价，每 100 万 token，闲时）：`deepseek-flash` 缓存命中 0.02、输入 1.0、输出 4.0；`deepseek-v4-pro` 缓存命中 0.15、输入 4.5、输出 13.5。reasoning token 按输出计费。北京时间工作日 09:00–12:00、14:00–18:00 是高峰，价格 ×2。

加 `--by-day` 会再按**北京时间日期**汇总，分成闲时 / 高峰 / 合计，方便和 DeepSeek 的账单（按北京日期出账）对账。注意日志里只有 worker 会话：初审、应用自身的 LLM 调用、手工调用会出现在账单里但不在这个统计里。

## 常见故障和处理

| 现象 | 原因 / 处理 |
|---|---|
| 日志里出现 `Insufficient Balance`，任务被标成 blocked | DeepSeek 余额不足（402）。调度器只把真正的错误事件（`"type":"error"` 或 `"is_error":true` 的行）当作 402，worker 在文档里写到这句话不会误判。充值后重跑。 |
| 多个 opencode 一起卡在 “cli starting” | 共享的 `opencode.db`（SQLite）争用。确认每个 worker 都有 `.pipeline/opencode-data`；没有 key 时会退回共享存储，只能一次跑一个。 |
| `找不到 opencode` | `npm install -g opencode-ai`。 |
| `找不到 claude` | 安装 Claude Code；二进制名可用环境变量 `PIPELINE_CLAUDE` 覆盖，opencode 可用 `PIPELINE_OPENCODE` 覆盖。 |
| `--runner claude` 启动即退出，提示需要 DeepSeek key | 设置 `DEEPSEEK_API_KEY`，或在主目录 `.env` 写 `NEXUS_DEEPSEEK_API_KEY=...`。 |
| 费用异常高，模型像是 pro | 检查 `opencode.json`、`PIPELINE_MODEL`、任务的 `model:`；非 `deepseek` 开头的名字会被 `deepseek_model_name` 收敛成 `deepseek-flash`，但显式写了 `deepseek-v4-pro` 仍会照用。 |
| worker 跑太久被终止 | 默认 45 分钟超时，日志里记退出码 124；可以用 `--timeout` 调大。终止后门禁仍会检查已有结果。 |
| 门禁失败、返工轮用完 | 看 `.pipeline/logs/<任务id>.log` 和 worktree 里的改动；分支不会推送。修好后重新派发该任务。 |
| worker 报契约 / 数据模型问题 | worker 会写 `.pipeline/blocked.md`；调度器停下并在 issue 上留言、打 `blocked` 标签。规划者修好契约并合进 main 后，删掉 worktree 里的 `.pipeline/blocked.md`，再用 `--only <任务id>` 重新派发。 |
| worker 试图在主目录 / main 上提交 | 主目录装了 pre-commit 钩子，直接拒绝。worker 只能在 task 分支的 worktree 里工作。 |
