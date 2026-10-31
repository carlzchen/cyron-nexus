#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml>=6"]
# ///
"""agent-pipeline 调度器。

把 planning/tasks.yaml 里的任务派给 DeepSeek worker（OpenCode）并行开发：
每个任务一个 git worktree + 分支，worker 写完后先过本地门禁
（目录所有权 + make ci），不过就把问题送回同一个 worker 改，过了才推分支、开 PR。

用法（在仓库主目录运行，不要在 worktree 里运行）：
    uv run pipeline/pipe.py doctor [--ping]
    uv run pipeline/pipe.py validate
    uv run pipeline/pipe.py issues [--wave N] [--dry-run]
    uv run pipeline/pipe.py dispatch --wave N [--only T01,T02] [--parallel 3] [--wait-ci] [--dry-run]
    uv run pipeline/pipe.py fix T03
    uv run pipeline/pipe.py status
    uv run pipeline/pipe.py cleanup [--all]
    python pipeline/pipe.py check-paths --branch task/T01 --base origin/main   # CI 用
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.exit("缺少 pyyaml。用 `uv run pipeline/pipe.py ...` 运行（会自动装），或 `pip install pyyaml`。")

# worker 永远不能碰的路径。目录以 / 结尾，其余是精确文件名。
PROTECTED = [
    "contracts/", "db/migrations/", "planning/", ".github/", "pipeline/", ".claude/",
    "_bmad/", "_bmad-output/",
    "Makefile", "AGENTS.md", "CLAUDE.md", "opencode.json", "README.md", ".gitignore",
]
DEFAULT_MODEL = "deepseek/deepseek-flash"
STATE_DIR = ".pipeline"
TASKS_FILE = "planning/tasks.yaml"
ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")

_print_lock = threading.Lock()


def say(msg: str, tid: str | None = None) -> None:
    with _print_lock:
        print(f"[{tid}] {msg}" if tid else msg, flush=True)


# ---------------------------------------------------------------- 进程与 git

def run(cmd, cwd=None, check=True, timeout=None, env=None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd, cwd=cwd, env=env, timeout=timeout, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"命令失败（{proc.returncode}）：{' '.join(map(str, cmd))}\n{proc.stdout.strip()}")
    return proc


def git(args, cwd, check=True) -> str:
    return run(["git", *args], cwd=cwd, check=check).stdout.strip()


def main_root() -> Path:
    """仓库主目录（即使在 worktree 里调用也返回主目录）。"""
    try:
        common = run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]).stdout.strip()
    except (RuntimeError, FileNotFoundError):
        sys.exit("当前目录不在 git 仓库里。")
    return Path(common).parent


def has_cmd(name: str) -> bool:
    return shutil.which(name) is not None


def tail(text: str, n: int) -> str:
    lines = text.rstrip().splitlines()
    return "\n".join(lines[-n:]) if len(lines) > n else "\n".join(lines)


# ---------------------------------------------------------------- 路径规则

def _static_prefix(pattern: str) -> tuple[str, bool]:
    idx = [pattern.index(c) for c in "*?[" if c in pattern]
    return (pattern[: min(idx)], True) if idx else (pattern, False)


def path_matches(path: str, pattern: str) -> bool:
    """dir/ 匹配目录下所有文件；含通配符按 fnmatch；否则精确匹配文件（或同名目录）。"""
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if any(c in pattern for c in "*?["):
        return fnmatch.fnmatchcase(path, pattern)
    return path == pattern or path.startswith(pattern + "/")


def patterns_overlap(a: str, b: str) -> bool:
    """保守判断两个路径模式会不会覆盖到同一个文件。"""
    pa, ga = _static_prefix(a)
    pb, gb = _static_prefix(b)

    def covers(x: str, glob: bool, y: str) -> bool:
        if glob or x.endswith("/"):
            return y.startswith(x)
        return y == x or y.startswith(x + "/")

    return covers(pa, ga, pb) or covers(pb, gb, pa)


def is_protected(path: str) -> bool:
    return any(path_matches(path, p) for p in PROTECTED)


def check_paths(changed: list[str], task: dict) -> list[str]:
    """返回越界改动的说明列表；空列表表示没问题。"""
    allowed = list(task.get("owned_paths", [])) + list(task.get("allow_paths", []))
    # planner_delegate: a planning task (contracts, migrations, plans) the planner hands to a worker and
    # reviews itself; it may write protected paths, but only the ones it lists explicitly.
    delegate = bool(task.get("planner_delegate"))
    problems = []
    for f in changed:
        if is_protected(f) and not (delegate and any(path_matches(f, p) for p in allowed)):
            problems.append(f"{f}（受保护路径，只有规划者能改）")
        elif not any(path_matches(f, p) for p in allowed):
            problems.append(f"{f}（不在本任务的 owned_paths / allow_paths 里）")
    return problems


def changed_files(cwd: Path, base_ref: str) -> list[str]:
    out = git(["diff", "--name-only", "--no-renames", f"{base_ref}...HEAD"], cwd)
    return [l for l in out.splitlines() if l.strip()]


# ---------------------------------------------------------------- tasks.yaml

def load_tasks_text(text: str, source: str) -> dict:
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        sys.exit(f"{source} 不是合法的 YAML：{e}")
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        sys.exit(f"{source} 顶层必须是对象，并包含 tasks 列表。")
    return data


def load_tasks(root: Path, ref: str | None = None) -> dict:
    if ref:
        text = run(["git", "show", f"{ref}:{TASKS_FILE}"], cwd=root).stdout
        return load_tasks_text(text, f"{ref}:{TASKS_FILE}")
    p = root / TASKS_FILE
    if not p.exists():
        sys.exit(f"找不到 {TASKS_FILE}。先在 Claude 里跑完阶段 5（/pipeline-task-split）。")
    return load_tasks_text(p.read_text(encoding="utf-8"), TASKS_FILE)


def validate(data: dict, root: Path | None = None) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    tasks = data.get("tasks", [])
    if not tasks:
        errors.append("tasks 为空。")
    required = {"id": str, "title": str, "wave": int, "owned_paths": list,
                "description": str, "acceptance": list, "tests": list}
    optional_lists = ["depends_on", "allow_paths", "refs", "edge_cases"]
    by_id: dict[str, dict] = {}          # 第一次出现的任务（id 重复时报错）
    entries: list[tuple[str, dict]] = []  # 全部任务，用于两两比较

    for i, t in enumerate(tasks):
        where = f"tasks[{i}]"
        if not isinstance(t, dict):
            errors.append(f"{where} 不是对象。")
            continue
        tid = t.get("id")
        if isinstance(tid, str):
            where = tid
        for k, typ in required.items():
            v = t.get(k)
            if v is None:
                errors.append(f"{where}: 缺少 {k}。")
            elif not isinstance(v, typ) or (typ is int and isinstance(v, bool)):
                errors.append(f"{where}: {k} 应该是 {typ.__name__}。")
            elif typ in (list, str) and not v:
                errors.append(f"{where}: {k} 不能为空。")
        for k in optional_lists:
            if k in t and not isinstance(t[k], list):
                errors.append(f"{where}: {k} 应该是列表。")
        if not isinstance(tid, str):
            continue
        if not ID_RE.match(tid):
            errors.append(f"{tid}: id 只能用字母开头的字母/数字/-/_，最长 32 位（会用作分支名 task/<id>）。")
        if tid in by_id:
            errors.append(f"{tid}: id 重复。")
        by_id.setdefault(tid, t)
        entries.append((tid, t))
        if isinstance(t.get("wave"), int) and t["wave"] < 1:
            errors.append(f"{tid}: wave 从 1 开始。")

        for key in ("owned_paths", "allow_paths"):
            for p in t.get(key) or []:
                if not isinstance(p, str) or not p.strip():
                    errors.append(f"{tid}: {key} 里有空值。")
                    continue
                if p.startswith("/") or ".." in Path(p).parts or p.startswith("./"):
                    errors.append(f"{tid}: {key} 里的 {p!r} 必须是仓库内的相对路径（不能以 / 或 ./ 开头，不能含 ..）。")
                for prot in PROTECTED:
                    if patterns_overlap(p, prot) and not t.get("planner_delegate"):
                        errors.append(f"{tid}: {key} 里的 {p!r} 覆盖了受保护路径 {prot!r}。")
                        break

        for ac in t.get("acceptance") or []:
            if isinstance(ac, dict):
                if not (ac.get("text") or ac.get("then")):
                    errors.append(f"{tid}: 验收标准 {ac.get('id', '?')} 缺少 text 或 then。")
            elif not isinstance(ac, str):
                errors.append(f"{tid}: 验收标准必须是字符串或对象。")

        owned = (t.get("owned_paths") or []) + (t.get("allow_paths") or [])
        for test in t.get("tests") or []:
            test_file = str(test).split("::")[0].split(" ")[0]
            if owned and not any(path_matches(test_file, p) for p in owned):
                warnings.append(f"{tid}: 测试 {test_file} 不在本任务可改的路径里，worker 没法创建它。")

        if root is not None:
            for ref in t.get("refs") or []:
                ref_file = str(ref).split("#")[0]
                if ref_file and not (root / ref_file).exists():
                    warnings.append(f"{tid}: 参考文件 {ref_file} 不存在。")

    # 依赖：必须存在，且在更早的波次（这同时保证了无环）
    for tid, t in entries:
        for dep in t.get("depends_on") or []:
            if dep not in by_id:
                errors.append(f"{tid}: 依赖的 {dep} 不存在。")
            elif isinstance(t.get("wave"), int) and isinstance(by_id[dep].get("wave"), int) \
                    and by_id[dep]["wave"] >= t["wave"]:
                errors.append(f"{tid}: 依赖的 {dep} 在 wave {by_id[dep]['wave']}，必须早于本任务的 wave {t['wave']}。")

    # 同一波次内目录不能重叠（否则并行时会冲突）
    for i, (a, ta) in enumerate(entries):
        for b, tb in entries[i + 1:]:
            for pa in ta.get("owned_paths") or []:
                for pb in tb.get("owned_paths") or []:
                    if not (isinstance(pa, str) and isinstance(pb, str)) or not patterns_overlap(pa, pb):
                        continue
                    if ta.get("wave") == tb.get("wave"):
                        errors.append(f"{a} 和 {b} 在同一个 wave {ta.get('wave')}，owned_paths 重叠：{pa!r} / {pb!r}。")
                    else:
                        warnings.append(f"{a}（wave {ta.get('wave')}）和 {b}（wave {tb.get('wave')}）的 owned_paths 重叠：{pa!r} / {pb!r}。跨波次可以，确认是有意的。")
    return errors, warnings


# ---------------------------------------------------------------- 状态文件

class State:
    """.pipeline/state.json：issue 号、PR 号、OpenCode session、最近一次结果。只在本机，不进 git。"""

    def __init__(self, root: Path):
        self.path = root / STATE_DIR / "state.json"
        self.lock = threading.Lock()
        self.data = {"tasks": {}}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                say(f"警告：{self.path} 损坏，已忽略。")
        self.data.setdefault("tasks", {})

    def get(self, tid: str) -> dict:
        with self.lock:
            return dict(self.data["tasks"].get(tid, {}))

    def update(self, tid: str, **kv) -> None:
        with self.lock:
            self.data["tasks"].setdefault(tid, {}).update(kv)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)


# ---------------------------------------------------------------- GitHub

def gh_available(root: Path) -> bool:
    return has_cmd("gh") and run(["gh", "auth", "status"], cwd=root, check=False).returncode == 0


def gh_json(args, cwd):
    out = run(["gh", *args], cwd=cwd).stdout
    return json.loads(out) if out.strip() else None


def ensure_labels(root: Path, waves) -> None:
    labels = [("pipeline", "5319e7", "由 agent-pipeline 管理"), ("blocked", "b60205", "worker 被契约问题卡住")]
    labels += [(f"wave-{w}", "0e8a16", f"第 {w} 波任务") for w in sorted(set(waves))]
    for name, color, desc in labels:
        run(["gh", "label", "create", name, "--color", color, "--description", desc, "--force"], cwd=root, check=False)


def pr_map(root: Path) -> dict[str, dict]:
    """分支名 -> 最新的 PR 信息。"""
    prs = gh_json(["pr", "list", "--state", "all", "--limit", "500",
                   "--json", "number,headRefName,state,isDraft,url,statusCheckRollup"], root) or []
    result: dict[str, dict] = {}
    for pr in sorted(prs, key=lambda p: p["number"]):
        result[pr["headRefName"]] = pr
    return result


def ci_summary(rollup) -> str:
    if not rollup:
        return "-"
    states = []
    for c in rollup:
        s = (c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
        states.append(s)
    if any(s in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE") for s in states):
        return "fail"
    if any(s in ("", "PENDING", "QUEUED", "IN_PROGRESS", "EXPECTED", "WAITING", "REQUESTED") for s in states):
        return "pending"
    return "pass"


# ---------------------------------------------------------------- 文本渲染

def render_ac(ac) -> str:
    if isinstance(ac, str):
        return ac
    head = f"**{ac['id']}** " if ac.get("id") else ""
    if ac.get("text"):
        return head + ac["text"]
    parts = [f"Given {ac['given']}" if ac.get("given") else "",
             f"When {ac['when']}" if ac.get("when") else "",
             f"Then {ac['then']}" if ac.get("then") else ""]
    return head + "；".join(p for p in parts if p)


def render_issue(task: dict) -> str:
    deps = ", ".join(task.get("depends_on") or []) or "无"
    lines = [
        f"> 由 agent-pipeline 生成。权威来源是 `{TASKS_FILE}` 中的 `{task['id']}`，两者不一致时以 yaml 为准。",
        "",
        f"**波次**：wave {task['wave']}　**依赖**：{deps}　**分支**：`task/{task['id']}`",
        "",
        "## 任务说明",
        task["description"].rstrip(),
        "",
        "## 只能修改这些路径",
        *[f"- `{p}`" for p in task["owned_paths"]],
        *[f"- `{p}`（额外允许）" for p in task.get("allow_paths") or []],
    ]
    if task.get("refs"):
        lines += ["", "## 参考", *[f"- `{r}`" for r in task["refs"]]]
    lines += ["", "## 验收标准", *[f"- [ ] {render_ac(a)}" for a in task["acceptance"]]]
    lines += ["", "## 必须存在并通过的测试", *[f"- `{t}`" for t in task["tests"]]]
    if task.get("edge_cases"):
        lines += ["", "## 必须覆盖的边界条件", *[f"- {e}" for e in task["edge_cases"]]]
    return "\n".join(lines) + "\n"


def build_prompt(task: dict, issue: int | None, base_ref: str) -> str:
    tid = task["id"]
    task_yaml = yaml.safe_dump(task, allow_unicode=True, sort_keys=False)
    issue_line = f"对应 GitHub issue #{issue}。" if issue else ""
    return f"""你是这个项目的开发 worker，负责且只负责任务 {tid}。{issue_line}

第一步：完整阅读仓库根目录的 AGENTS.md，严格遵守其中所有规则。然后阅读下面任务条目 refs 里列出的每个文件。

任务条目（来自 {TASKS_FILE}，这是你的全部需求）：
```yaml
{task_yaml}```

工作要求：
1. 只新增或修改 owned_paths / allow_paths 里的文件。其他任何文件都不要动，包括格式化、重命名和删除。
2. 每条验收标准至少对应一条单测；tests 里列出的测试必须存在并通过；edge_cases 里的每一项都要有测试。
3. 开发中只跑你自己的测试和 lint（命令见 AGENTS.md 第 7 条）直到通过；完整 `make ci` 由调度器门禁统一运行。不准删除、跳过或放宽测试来让它通过。
4. 用 git 提交你的改动，提交信息格式：`{tid}: <做了什么>`。
5. 不要 git push，不要创建 PR，不要切换或新建分支——调度器会处理这些。
6. 把 PR 描述按 .github/PULL_REQUEST_TEMPLATE.md 的格式写进 `.pipeline/pr-body.md`（这个目录不进 git，不用提交）。
7. 如果契约（contracts/）、数据模型（planning/data-model.md）或任务描述有错误、矛盾或缺失，导致无法按规格完成：
   不要绕过，不要自己改受保护文件。把问题、证据和你建议的改法写进 `.pipeline/blocked.md`，然后立即停止。

基准分支是 {base_ref}。完成后简短说明你做了什么。"""


def render_feedback(problems: list[str], base_ref: str) -> str:
    body = "\n\n".join(problems)
    return f"""上一轮的结果没有通过调度器的门禁检查。问题如下：

{body}

请修复以上问题：
- 越界改动的文件要还原：已有文件用 `git checkout {base_ref} -- <文件>`，新增文件用 `git rm --cached <文件>` 并删除，然后提交。
- 测试或 lint 失败：读完整报错，改实现（不是改测试的断言），再跑相关测试和 lint 直到通过（门禁会重新跑完整 `make ci`）。
- 改完后提交（提交信息仍以任务 id 开头），并更新 `.pipeline/pr-body.md`。
- 仍然不要 push、不要建 PR、不要切分支。如果问题根源在契约或数据模型，写 `.pipeline/blocked.md` 后停止。"""


# ---------------------------------------------------------------- 调度上下文

@dataclass
class Ctx:
    root: Path
    data: dict
    state: State
    model: str
    remote: str | None
    base: str
    base_ref: str
    worktree_root: Path
    log_dir: Path
    opencode_bin: str = "opencode"
    runner: str = "opencode"  # opencode | claude (Claude Code against DeepSeek's Anthropic-compatible API)
    claude_bin: str = "claude"
    model_forced: bool = False
    auto: bool = True
    parallel: int = 3
    gate_parallel: int = 3
    max_rounds: int = 2
    ci_rounds: int = 2
    timeout_s: int = 45 * 60
    ci_timeout_s: int = 20 * 60
    gate_cmd: list = field(default_factory=lambda: ["make", "ci"])
    use_gh: bool = True
    push: bool = True
    wait_ci: bool = False
    restart: bool = False
    dry_run: bool = False
    git_lock: threading.Lock = field(default_factory=threading.Lock)
    gate_sem: threading.Semaphore | None = None


def read_model(root: Path) -> str:
    p = root / "opencode.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8")).get("model") or DEFAULT_MODEL
        except json.JSONDecodeError:
            pass
    return DEFAULT_MODEL


def make_ctx(args, need_gh: bool = True) -> Ctx:
    root = main_root()
    data = load_tasks(root)
    remotes = git(["remote"], root, check=False).split()
    remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)
    base = data.get("base_branch") or "main"
    no_pr = getattr(args, "no_pr", False)
    use_gh = (not no_pr) and need_gh and remote is not None and gh_available(root)
    if need_gh and not no_pr and not use_gh:
        sys.exit("需要 GitHub：确认有 origin 远程仓库，并且 `gh auth status` 已登录。只想在本地试跑可以加 --no-pr。")
    wt_root = Path(os.environ.get("PIPELINE_WORKTREES") or (root.parent / f"{root.name}.worktrees"))
    ctx = Ctx(
        root=root, data=data, state=State(root),
        model=getattr(args, "model", None) or os.environ.get("PIPELINE_MODEL") or read_model(root),
        remote=remote, base=base,
        base_ref=f"{remote}/{base}" if (remote and not no_pr) else base,
        worktree_root=wt_root, log_dir=root / STATE_DIR / "logs",
        opencode_bin=os.environ.get("PIPELINE_OPENCODE", "opencode"),
        runner=getattr(args, "runner", None) or os.environ.get("PIPELINE_RUNNER", "opencode"),
        claude_bin=os.environ.get("PIPELINE_CLAUDE", "claude"),
        use_gh=use_gh, push=use_gh,
        model_forced=bool(getattr(args, "model", None) or os.environ.get("PIPELINE_MODEL")),
    )
    for k in ("parallel", "gate_parallel", "max_rounds", "ci_rounds", "wait_ci", "restart", "dry_run"):
        if getattr(args, k, None) is not None:
            setattr(ctx, k, getattr(args, k))
    if getattr(args, "timeout", None):
        ctx.timeout_s = int(args.timeout * 60)
    if os.environ.get("PIPELINE_GATE"):
        ctx.gate_cmd = ["sh", "-c", os.environ["PIPELINE_GATE"]]
    return ctx


def task_by_id(ctx: Ctx, tid: str) -> dict:
    for t in ctx.data["tasks"]:
        if t.get("id") == tid:
            return t
    sys.exit(f"{TASKS_FILE} 里没有任务 {tid}。")


# ---------------------------------------------------------------- worker 交互

def ensure_worktree(ctx: Ctx, tid: str) -> Path:
    branch = f"task/{tid}"
    wt = ctx.worktree_root / tid
    with ctx.git_lock:
        if ctx.restart and wt.exists():
            git(["worktree", "remove", "--force", str(wt)], ctx.root, check=False)
            git(["branch", "-D", branch], ctx.root, check=False)
            ctx.state.update(tid, session=None, result=None)
        if wt.exists():
            return wt
        git(["worktree", "prune"], ctx.root, check=False)
        ctx.worktree_root.mkdir(parents=True, exist_ok=True)
        if git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], ctx.root, check=False):
            git(["worktree", "add", str(wt), branch], ctx.root)
        else:
            git(["worktree", "add", "-b", branch, str(wt), ctx.base_ref], ctx.root)
    (wt / STATE_DIR).mkdir(exist_ok=True)
    return wt


_SESSION_KEYS = ("sessionID", "sessionId", "session_id")


def extract_session_id(text: str) -> str | None:
    def walk(o):
        if isinstance(o, dict):
            for k in _SESSION_KEYS:
                if isinstance(o.get(k), str) and o[k]:
                    return o[k]
            for v in o.values():
                r = walk(v)
                if r:
                    return r
        elif isinstance(o, list):
            for v in o:
                r = walk(v)
                if r:
                    return r
        return None

    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            r = walk(json.loads(line))
        except json.JSONDecodeError:
            continue
        if r:
            return r
    m = re.search(r"\bses_[A-Za-z0-9]{6,}\b", text)
    return m.group(0) if m else None


def task_model(ctx: Ctx, tid: str) -> str:
    """Per-task `model:` in tasks.yaml (e.g. high-complexity tasks on deepseek-v4-pro) unless --model forces one."""
    if ctx.model_forced:
        return ctx.model
    for t in ctx.data.get("tasks", []):
        if isinstance(t, dict) and t.get("id") == tid and t.get("model"):
            return str(t["model"])
    return ctx.model


#: Claude Code reads the repo's CLAUDE.md, which holds the *planner's* rules; workers must follow AGENTS.md.
CLAUDE_WORKER_PROMPT = (
    "You are a DeepSeek worker started by pipeline/pipe.py, not the planner. Ignore the planner/reviewer role "
    "described in CLAUDE.md; your rules are AGENTS.md (read it first). Work only inside the current directory "
    "(your git worktree) with relative paths, only change the task's owned_paths, commit with "
    "`git commit -m '<task id>: ...'`, never push, never switch branches."
)


def deepseek_model_name(model: str) -> str:
    """'deepseek/deepseek-flash' -> 'deepseek-flash'. Never let a claude-opus name through: DeepSeek maps it
    to deepseek-v4-pro (expensive)."""
    name = model.split("/")[-1]
    return name if name.startswith("deepseek") else "deepseek-flash"


def claude_env(wt: Path, model: str) -> dict:
    """Claude Code pointed at DeepSeek, one config dir per worker (no shared state between workers, unlike
    opencode's SQLite). Inherited Claude/Anthropic variables from the planner's own session are dropped so the
    worker cannot pick up the planner's credentials or nested-session markers."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC"))}
    key = _deepseek_key(main_root())
    if not key:
        sys.exit("--runner claude 需要 DeepSeek key：设置 DEEPSEEK_API_KEY 或在 .env 里填 NEXUS_DEEPSEEK_API_KEY。")
    config = wt / STATE_DIR / "claude-config"
    config.mkdir(parents=True, exist_ok=True)
    name = deepseek_model_name(model)
    env.update(
        CLAUDE_CONFIG_DIR=str(config),
        ANTHROPIC_BASE_URL="https://api.deepseek.com/anthropic",
        ANTHROPIC_API_KEY=key,
        ANTHROPIC_MODEL=name,
        ANTHROPIC_SMALL_FAST_MODEL=name,
        ANTHROPIC_DEFAULT_OPUS_MODEL=name,
        ANTHROPIC_DEFAULT_SONNET_MODEL=name,
        ANTHROPIC_DEFAULT_HAIKU_MODEL=name,
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        DISABLE_AUTOUPDATER="1",
        DISABLE_TELEMETRY="1",
    )
    home_data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    env.update(UV_PYTHON_INSTALL_DIR=str(home_data / "uv" / "python"), UV_TOOL_DIR=str(home_data / "uv" / "tools"))
    return env


def worker_command(ctx: Ctx, model: str, message: str, session: str | None) -> list[str]:
    if ctx.runner == "claude":
        cmd = [
            ctx.claude_bin, "-p", "--output-format", "stream-json", "--verbose",
            "--model", deepseek_model_name(model),
            "--permission-mode", "bypassPermissions",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers": {}}',
            "--append-system-prompt", CLAUDE_WORKER_PROMPT,
        ]
        if session:
            cmd += ["--resume", session]
        return cmd + [message]
    # opencode v2 removed --dir; --standalone runs a private server rooted at cwd (the worktree)
    cmd = [ctx.opencode_bin, "run", "--standalone", "-m", model, "--format", "json"]
    if ctx.auto:
        cmd.append("--auto")
    if session:
        cmd += ["-s", session]
    return cmd + [message]


def call_worker(ctx: Ctx, tid: str, wt: Path, message: str, session: str | None) -> tuple[str | None, int]:
    model = task_model(ctx, tid)
    cmd = worker_command(ctx, model, message, session)
    ctx.log_dir.mkdir(parents=True, exist_ok=True)
    log = ctx.log_dir / f"{tid}.log"
    with open(log, "a", encoding="utf-8") as f:
        f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} session={session or 'new'} model={model} runner={ctx.runner}\n")
        f.write(message + "\n----- output\n")
        f.flush()
        start = f.tell()
        try:
            env = claude_env(wt, model) if ctx.runner == "claude" else worker_env(wt)
            proc = subprocess.Popen(cmd, cwd=wt, stdout=f, stderr=subprocess.STDOUT, text=True, env=env)
            code = proc.wait(timeout=ctx.timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            f.write(f"\n[调度器] 超时 {ctx.timeout_s // 60} 分钟，已终止。\n")
            code = 124
        except FileNotFoundError:
            binary = ctx.claude_bin if ctx.runner == "claude" else ctx.opencode_bin
            sys.exit(f"找不到 {binary}。opencode：`npm install -g opencode-ai`；claude：安装 Claude Code。")
    with open(log, encoding="utf-8", errors="replace") as f:
        f.seek(start)
        output = f.read()
    return extract_session_id(output) or session, code


@dataclass
class Gate:
    status: str  # ok | fail | blocked
    problems: list = field(default_factory=list)
    blocked_text: str = ""


def _deepseek_key(root: Path) -> str:
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    if key:
        return key
    env_file = root / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("NEXUS_DEEPSEEK_API_KEY="):
                return line.split("=", 1)[1].strip()
    return ""


def worker_env(wt: Path) -> dict:
    """Per-worker opencode data dir: all workers sharing ~/.local/share/opencode/opencode.db (SQLite) hang at
    "cli starting" once several start together (2026-10-26). The key then comes from DEEPSEEK_API_KEY / .env,
    because the stored login lives in that shared database. uv keeps its own Python/tools location."""
    env = dict(os.environ)
    key = _deepseek_key(main_root())
    if not key:
        return env  # no key available: fall back to the shared store (works for one worker at a time)
    data = wt / STATE_DIR / "opencode-data"
    data.mkdir(parents=True, exist_ok=True)
    home_data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    env.update(
        XDG_DATA_HOME=str(data),
        DEEPSEEK_API_KEY=key,
        UV_PYTHON_INSTALL_DIR=str(home_data / "uv" / "python"),
        UV_TOOL_DIR=str(home_data / "uv" / "tools"),
    )
    return env


def local_gate(ctx: Ctx, task: dict, wt: Path) -> Gate:
    tid = task["id"]
    blocked = wt / STATE_DIR / "blocked.md"
    if blocked.exists() and blocked.read_text(encoding="utf-8").strip():
        return Gate("blocked", blocked_text=blocked.read_text(encoding="utf-8"))

    if git(["status", "--porcelain"], wt):
        git(["add", "-A"], wt)
        git(["commit", "-q", "-m", f"{tid}: 提交 worker 未提交的改动"], wt)

    if int(git(["rev-list", "--count", f"{ctx.base_ref}..HEAD"], wt) or 0) == 0:
        return Gate("fail", ["【没有提交】分支上没有任何新提交。请按任务实现并提交。"])

    # 有提交但净改动为空（例如先提交实现、之后工作区文件被删、又被上面的自动提交带走）也不算完成
    if not changed_files(wt, ctx.base_ref):
        return Gate("fail", ["【没有改动】分支相对基准没有任何净改动（实现文件可能被删除）。请恢复实现并提交。"])
    missing_tests = [t for t in task.get("tests") or [] if not (wt / t).exists()]
    if missing_tests:
        return Gate("fail", ["【缺少测试文件】tasks.yaml 要求的测试文件不存在：\n" + "\n".join(f"- {t}" for t in missing_tests)])

    problems = []
    violations = check_paths(changed_files(wt, ctx.base_ref), task)
    if violations:
        problems.append("【越界改动】以下文件不允许本任务修改：\n" + "\n".join(f"- {v}" for v in violations))

    # Workers mostly wait on the model API, so --parallel can be high (up to ~20); the CPU/Docker-heavy
    # gate (make ci with testcontainers) is throttled separately by --gate-parallel.
    if ctx.gate_sem is None:
        with ctx.git_lock:
            if ctx.gate_sem is None:
                ctx.gate_sem = threading.Semaphore(max(1, ctx.gate_parallel))
    try:
        with ctx.gate_sem:
            res = run(ctx.gate_cmd, cwd=wt, check=False, timeout=ctx.timeout_s)
        if res.returncode != 0:
            problems.append(f"【{' '.join(ctx.gate_cmd)} 失败，退出码 {res.returncode}】最后 150 行输出：\n```\n{tail(res.stdout, 150)}\n```")
    except subprocess.TimeoutExpired:
        problems.append(f"【{' '.join(ctx.gate_cmd)} 超时】可能有测试卡死或在等待输入。")
    return Gate("ok" if not problems else "fail", problems)


def _out_of_balance(ctx: Ctx, tid: str) -> bool:
    """402 from DeepSeek: every further round would fail the same way, so stop instead of burning reworks."""
    log = ctx.root / STATE_DIR / "logs" / f"{tid}.log"
    try:
        tail = log.read_text(encoding="utf-8", errors="replace")[-20000:]
    except OSError:
        return False
    # Only real error events count: a worker may legitimately *write* the phrase (e.g. in docs it produces).
    return any(
        "Insufficient Balance" in line and ('"type":"error"' in line or '"is_error":true' in line)
        for line in tail.splitlines()
    )


def work_until_green(ctx: Ctx, task: dict, wt: Path, first_message: str | None, rounds: int) -> Gate:
    """先发 first_message（可为空），然后反复：门禁 → 不过就把问题发回 worker。"""
    tid = task["id"]
    session = ctx.state.get(tid).get("session")
    if first_message:
        say("worker 开工……" if not session else "把新问题发给 worker……", tid)
        session, code = call_worker(ctx, tid, wt, first_message, session)
        ctx.state.update(tid, session=session)
        if code != 0:
            say(f"OpenCode 退出码 {code}（详见 .pipeline/logs/{tid}.log），继续检查结果。", tid)
        if _out_of_balance(ctx, tid):
            return Gate("blocked", blocked_text="DeepSeek 余额不足（402 Insufficient Balance）：请充值后重跑。")
    gate = local_gate(ctx, task, wt)
    for i in range(rounds):
        if gate.status != "fail":
            break
        say(f"门禁未通过，第 {i + 1}/{rounds} 轮返工……", tid)
        msg = render_feedback(gate.problems, ctx.base_ref)
        if not session:  # 拿不到 session 时带上完整任务重新开一个
            msg = build_prompt(task, ctx.state.get(tid).get("issue"), ctx.base_ref) + "\n\n" + msg
        session, _ = call_worker(ctx, tid, wt, msg, session)
        ctx.state.update(tid, session=session)
        gate = local_gate(ctx, task, wt)
    return gate


def report_blocked(ctx: Ctx, task: dict, text: str) -> None:
    tid = task["id"]
    issue = ctx.state.get(tid).get("issue")
    ctx.state.update(tid, result="blocked")
    say("worker 报告被契约/数据模型问题卡住，需要规划者决定。", tid)
    if ctx.use_gh and issue:
        body = f"## [BLOCKED] worker 需要规划者决定\n\n{text}\n\n---\n规划者修复契约并合进 main 后，删掉 worktree 里的 `.pipeline/blocked.md`，再运行 `pipe.py dispatch --only {tid}`。"
        run(["gh", "issue", "comment", str(issue), "--body", body], cwd=ctx.root, check=False)
        run(["gh", "issue", "edit", str(issue), "--add-label", "blocked"], cwd=ctx.root, check=False)


def push_and_open_pr(ctx: Ctx, task: dict, wt: Path) -> int | None:
    tid = task["id"]
    branch = f"task/{tid}"
    run(["git", "push", "--force-with-lease", "-u", ctx.remote, branch], cwd=wt)
    existing = gh_json(["pr", "list", "--head", branch, "--state", "open", "--json", "number"], ctx.root) or []
    if existing:
        num = existing[0]["number"]
        say(f"已推送到现有 PR #{num}。", tid)
        return num
    body_file = wt / STATE_DIR / "pr-body.md"
    body = body_file.read_text(encoding="utf-8") if body_file.exists() else \
        f"## 任务\n{tid}: {task['title']}\n\n（worker 没有写 PR 描述）\n"
    issue = ctx.state.get(tid).get("issue")
    if issue and not re.search(rf"(?i)\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s+#{issue}\b", body):
        body = f"Closes #{issue}\n\n{body}"
    final = wt / STATE_DIR / "pr-body.final.md"
    final.write_text(body, encoding="utf-8")
    run(["gh", "pr", "create", "--base", ctx.base, "--head", branch,
         "--title", f"{tid}: {task['title']}", "--body-file", str(final),
         "--label", "pipeline", "--label", f"wave-{task['wave']}"], cwd=ctx.root)
    num = gh_json(["pr", "view", branch, "--json", "number"], ctx.root)["number"]
    say(f"已开 PR #{num}。", tid)
    return num


def collect_pr_feedback(ctx: Ctx, tid: str, pr: int) -> str:
    """失败的 CI 日志 + 还没发给过 worker 的 review 意见。"""
    branch = f"task/{tid}"
    seen = set(ctx.state.get(tid).get("feedback_seen") or [])
    parts = []

    head = gh_json(["pr", "view", str(pr), "--json", "headRefOid"], ctx.root)["headRefOid"]
    runs = gh_json(["run", "list", "--branch", branch, "--limit", "10",
                    "--json", "databaseId,conclusion,headSha,name"], ctx.root) or []
    for r in runs:
        if r.get("headSha") == head and r.get("conclusion") in ("failure", "timed_out", "cancelled"):
            log = run(["gh", "run", "view", str(r["databaseId"]), "--log-failed"], cwd=ctx.root, check=False).stdout
            parts.append(f"【CI 失败：{r.get('name')}】最后 200 行：\n```\n{tail(log, 200)}\n```")

    view = gh_json(["pr", "view", str(pr), "--json", "reviews,comments"], ctx.root) or {}
    for rv in view.get("reviews") or []:
        key = f"review:{rv.get('id')}"
        if rv.get("body", "").strip() and key not in seen:
            parts.append(f"【Review（{rv.get('author', {}).get('login')}, {rv.get('state')}）】\n{rv['body']}")
            seen.add(key)
    for c in view.get("comments") or []:
        key = f"comment:{c.get('id')}"
        if c.get("body", "").strip() and key not in seen:
            parts.append(f"【PR 评论（{c.get('author', {}).get('login')}）】\n{c['body']}")
            seen.add(key)
    inline = run(["gh", "api", f"repos/{{owner}}/{{repo}}/pulls/{pr}/comments", "--paginate"],
                 cwd=ctx.root, check=False)
    if inline.returncode == 0 and inline.stdout.strip():
        try:
            for c in json.loads(inline.stdout):
                key = f"inline:{c.get('id')}"
                if key not in seen:
                    parts.append(f"【代码行评论 {c.get('path')}:{c.get('line') or c.get('original_line')}】\n{c.get('body')}")
                    seen.add(key)
        except json.JSONDecodeError:
            pass
    ctx.state.update(tid, feedback_seen=sorted(seen))
    return "\n\n".join(parts)


def wait_checks(ctx: Ctx, pr: int) -> str:
    """返回 pass / fail / none。"""
    time.sleep(15)  # 等 GitHub 把 check 挂上
    try:
        res = run(["gh", "pr", "checks", str(pr), "--watch", "--interval", "30"],
                  cwd=ctx.root, check=False, timeout=ctx.ci_timeout_s)
    except subprocess.TimeoutExpired:
        return "fail"
    if "no checks reported" in res.stdout.lower():
        return "none"
    return "pass" if res.returncode == 0 else "fail"


def ci_loop(ctx: Ctx, task: dict, wt: Path, pr: int) -> str:
    tid = task["id"]
    for i in range(ctx.ci_rounds + 1):
        say(f"等待 PR #{pr} 的 CI……", tid)
        result = wait_checks(ctx, pr)
        if result in ("pass", "none"):
            ctx.state.update(tid, result="pr_open", ci=result)
            say("CI 通过，等你合并。" if result == "pass" else "这个仓库没有配置 CI。", tid)
            return result
        if i == ctx.ci_rounds:
            break
        feedback = collect_pr_feedback(ctx, tid, pr)
        if not feedback:
            break
        say(f"CI 失败，第 {i + 1}/{ctx.ci_rounds} 轮把日志发回 worker……", tid)
        gate = work_until_green(ctx, task, wt, render_feedback([feedback], ctx.base_ref), ctx.max_rounds)
        if gate.status != "ok":
            break
        run(["git", "push", "--force-with-lease", ctx.remote, f"task/{tid}"], cwd=wt)
    ctx.state.update(tid, result="pr_open", ci="fail")
    say(f"CI 仍未通过，需要你看一下 PR #{pr}。", tid)
    return "fail"


def run_task(ctx: Ctx, task: dict) -> str:
    tid = task["id"]
    try:
        wt = ensure_worktree(ctx, tid)
        st = ctx.state.get(tid)
        ctx.state.update(tid, worktree=str(wt), branch=f"task/{tid}", result="running")
        resuming = bool(st.get("session")) and not ctx.restart
        first = None if resuming else build_prompt(task, st.get("issue"), ctx.base_ref)
        if resuming:
            say("已有 worker 会话，先检查当前结果再决定是否返工。", tid)
        gate = work_until_green(ctx, task, wt, first, ctx.max_rounds)

        if gate.status == "blocked":
            report_blocked(ctx, task, gate.blocked_text)
            return "blocked"
        if gate.status != "ok":
            ctx.state.update(tid, result="gate_failed")
            say(f"{ctx.max_rounds} 轮返工后门禁仍未通过，没有推送。worktree：{wt}，日志：.pipeline/logs/{tid}.log", tid)
            return "gate_failed"

        say("本地门禁通过。", tid)
        slim_worktree(wt)
        if not ctx.push:
            ctx.state.update(tid, result="local_ok")
            return "local_ok"
        pr = push_and_open_pr(ctx, task, wt)
        ctx.state.update(tid, pr=pr, result="pr_open")
        if ctx.wait_ci and pr:
            return "pr_open" if ci_loop(ctx, task, wt, pr) != "fail" else "ci_failed"
        return "pr_open"
    except Exception as e:  # noqa: BLE001 — 单个任务失败不影响其他任务
        ctx.state.update(tid, result="error", error=str(e)[:2000])
        say(f"出错：{e}", tid)
        return "error"


# ---------------------------------------------------------------- 子命令

def cmd_validate(args) -> int:
    root = main_root()
    data = load_tasks(root)
    errors, warnings = validate(data, root)
    for w in warnings:
        print(f"警告：{w}")
    for e in errors:
        print(f"错误：{e}")
    waves: dict[int, list[str]] = {}
    for t in data["tasks"]:
        if isinstance(t, dict) and isinstance(t.get("wave"), int):
            waves.setdefault(t["wave"], []).append(str(t.get("id")))
    if errors:
        print(f"\n未通过：{len(errors)} 个错误，{len(warnings)} 个警告。")
        return 1
    print(f"\n通过：{len(data['tasks'])} 个任务，{len(warnings)} 个警告。")
    for w in sorted(waves):
        print(f"  wave {w}: {', '.join(waves[w])}")
    return 0


def cmd_check_paths(args) -> int:
    root = main_root()
    tid = args.task or (args.branch[len("task/"):] if args.branch and args.branch.startswith("task/") else None)
    if not tid:
        print("不是任务分支，跳过目录所有权检查。")
        return 0
    data = load_tasks(root, ref=args.tasks_ref or args.base)
    task = next((t for t in data["tasks"] if t.get("id") == tid), None)
    if task is None:
        print(f"::error::{args.tasks_ref or args.base}:{TASKS_FILE} 里没有任务 {tid}。")
        return 1
    problems = check_paths(changed_files(Path.cwd(), args.base), task)
    if not problems:
        print(f"{tid}: 目录所有权检查通过。")
        return 0
    for p in problems:
        print(f"::error file={p.split('（')[0]}::{tid} 越界：{p}")
    print(f"\n{tid}: {len(problems)} 个文件越界。允许的路径：{task.get('owned_paths')} + {task.get('allow_paths') or []}")
    return 1


def cmd_issues(args) -> int:
    root = main_root()
    data = load_tasks(root)
    errors, _ = validate(data, root)
    if errors:
        print("tasks.yaml 没通过校验，先运行 validate。")
        return 1
    tasks = [t for t in data["tasks"] if args.wave is None or t["wave"] == args.wave]
    state = State(root)
    if args.dry_run:
        for t in tasks:
            print(f"===== {t['id']}: {t['title']}\n{render_issue(t)}")
        return 0
    if not gh_available(root):
        sys.exit("gh 没登录或没装：`gh auth login`。")
    ensure_labels(root, [t["wave"] for t in tasks])
    existing = gh_json(["issue", "list", "--label", "pipeline", "--state", "all", "--limit", "500",
                        "--json", "number,title"], root) or []
    by_tid = {}
    for i in existing:
        m = re.match(r"^([A-Za-z][A-Za-z0-9_-]*):", i["title"])
        if m:
            by_tid[m.group(1)] = i["number"]
    for t in tasks:
        tid = t["id"]
        if tid in by_tid:
            state.update(tid, issue=by_tid[tid])
            print(f"{tid}: 已有 issue #{by_tid[tid]}")
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write(render_issue(t))
            body_path = f.name
        out = run(["gh", "issue", "create", "--title", f"{tid}: {t['title']}", "--body-file", body_path,
                   "--label", "pipeline", "--label", f"wave-{t['wave']}"], cwd=root).stdout
        os.unlink(body_path)
        m = re.search(r"/issues/(\d+)", out)
        num = int(m.group(1)) if m else None
        state.update(tid, issue=num)
        print(f"{tid}: 新建 issue #{num}")
    return 0


def preflight(ctx: Ctx) -> None:
    """派发前确认规划产物已经提交并推送，否则 worker 拿到的是旧契约。"""
    dirty = git(["status", "--porcelain", "--", "planning", "contracts", "db", "Makefile",
                 "AGENTS.md", "opencode.json", ".github"], ctx.root)
    if dirty:
        sys.exit("规划产物有未提交的改动（worker 看不到）：\n" + dirty + "\n先提交并推送到 main。")
    if ctx.remote and ctx.push:
        git(["fetch", "-q", ctx.remote, ctx.base], ctx.root)
        ahead = git(["rev-list", "--count", f"{ctx.remote}/{ctx.base}..{ctx.base}"], ctx.root, check=False)
        if ahead and ahead != "0":
            sys.exit(f"本地 {ctx.base} 比 {ctx.remote}/{ctx.base} 多 {ahead} 个提交，先 `git push`。worker 基于远程分支开工。")
    mk = ctx.root / "Makefile"
    if ctx.gate_cmd[:2] == ["make", "ci"] and mk.exists() and "尚未配置" in mk.read_text(encoding="utf-8"):
        sys.exit("Makefile 的 test/lint 还没配置（阶段 3 的产出）。没有测试门禁就派发，等于不检查。")


MAIN_GUARD = """#!/bin/sh
# Planner-installed guard v2 (planner-only): workers must never commit in the main checkout, on any branch.
# Wave-1 incident: commits on main; wave-7 incident: a worker switched the main checkout to task/T39 and
# five workers committed there. Planner commits set NEXUS_PLANNER_COMMIT=1.
[ -n "$NEXUS_PLANNER_COMMIT" ] && exit 0
branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null)
top=$(cd "$(git rev-parse --show-toplevel)" && pwd -P)
main_top=$(cd "$(git rev-parse --git-common-dir)/.." && pwd -P)
if [ "$branch" = "main" ] || [ "$top" = "$main_top" ]; then
  echo "pre-commit: the main checkout is planner-only. Work in your own worktree (relative paths only)." >&2
  exit 1
fi
"""


def ensure_main_guard(root: Path) -> None:
    """Shared hooks dir applies to every worktree; keep workers off main (first-run incident)."""
    hooks = Path(git(["rev-parse", "--path-format=absolute", "--git-common-dir"], root)) / "hooks"
    hook = hooks / "pre-commit"
    if not hook.exists() or "guard v2" not in hook.read_text(encoding="utf-8", errors="replace"):
        hooks.mkdir(parents=True, exist_ok=True)
        hook.write_text(MAIN_GUARD, encoding="utf-8")
        hook.chmod(0o755)
        say("已安装 main 分支提交保护钩子（规划者提交需设置 NEXUS_PLANNER_COMMIT=1）")


#: DeepSeek list prices, CNY per 1M tokens at OFF-PEAK (api-docs.deepseek.com/zh-cn/quick_start/pricing, 2026-10-26).
#: Peak = weekdays 09:00-12:00 and 14:00-18:00 Beijing time, billed at 2x. Reasoning tokens are billed as output.
#: opencode's "input" excludes cache hits (calibrated: 2026-10-25 bill 18.32 CNY vs 17.73 computed).
DEEPSEEK_PRICES_CNY: dict[str, dict[str, float]] = {
    "deepseek-flash": {"cache_hit": 0.02, "input": 1.0, "output": 4.0},
    "deepseek-v4-pro": {"cache_hit": 0.15, "input": 4.5, "output": 13.5},
}
BEIJING = __import__("datetime").timezone(__import__("datetime").timedelta(hours=8))


def _price_key(model: str) -> str:
    name = model.split("/")[-1]
    return "deepseek-v4-pro" if "pro" in name else "deepseek-flash"


def is_peak(ts_ms: int) -> bool:
    """DeepSeek peak window in Beijing time (public holidays are not modelled: they only make the estimate high)."""
    import datetime as _dt

    t = _dt.datetime.fromtimestamp(ts_ms / 1000, BEIJING)
    return t.weekday() < 5 and (9 <= t.hour < 12 or 14 <= t.hour < 18)


def step_cost_cny(tokens: dict, model: str, ts_ms: int) -> float:
    price = DEEPSEEK_PRICES_CNY[_price_key(model)]
    factor = 2.0 if is_peak(ts_ms) else 1.0
    cache = int((tokens.get("cache") or {}).get("read", 0))
    out = int(tokens.get("output", 0)) + int(tokens.get("reasoning", 0))
    cny = cache * price["cache_hit"] + int(tokens.get("input", 0)) * price["input"] + out * price["output"]
    return factor * cny / 1e6


def cmd_cost(args) -> int:
    """DeepSeek cost per task and per Beijing day from .pipeline/logs/<task>.log (opencode step_finish events).

    Prices are CNY list prices with the peak/off-peak factor, so `--by-day` can be reconciled with the DeepSeek
    bill (which is per Beijing day). Only worker sessions are in the logs: pre-reviews, the app's own LLM calls
    and manual API calls appear on the bill but not here.
    """
    import datetime as _dt

    root = main_root()
    data = load_tasks(root)
    log_dir = root / STATE_DIR / "logs"
    default_model = DEFAULT_MODEL
    rows = []
    by_day: dict[str, list[float]] = {}
    totals = [0, 0, 0, 0.0, 0]
    for t in sorted(data.get("tasks", []), key=lambda t: (t.get("wave", 0), str(t.get("id")))):
        f = log_dir / f"{t['id']}.log"
        if not f.exists():
            continue
        model = str(t.get("model") or default_model)
        i = o = c = steps = 0
        cny = 0.0
        header_ts = 0
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("===== "):
                try:  # "===== 2026-10-27 11:20:03 session=... runner=..." (local time)
                    header_ts = int(time.mktime(time.strptime(line[6:25], "%Y-%m-%d %H:%M:%S")) * 1000)
                except ValueError:
                    pass
                continue
            if '"step_finish"' in line:  # opencode: one event per step
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                tok = (ev.get("part") or {}).get("tokens") or {}
                ts = int(ev.get("timestamp") or 0)
            elif line.startswith('{"type":"result"'):  # Claude Code: one result per invocation
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                u = ev.get("usage") or {}
                tok = {
                    "input": int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0),
                    "output": int(u.get("output_tokens") or 0),
                    "cache": {"read": int(u.get("cache_read_input_tokens") or 0)},
                }
                ts = header_ts
            else:
                continue
            step = step_cost_cny(tok, model, ts)
            i += int(tok.get("input", 0))
            o += int(tok.get("output", 0)) + int(tok.get("reasoning", 0))
            c += int((tok.get("cache") or {}).get("read", 0))
            cny += step
            steps += 1
            day = _dt.datetime.fromtimestamp(ts / 1000, BEIJING).strftime("%Y-%m-%d")
            d = by_day.setdefault(day, [0.0, 0.0])
            d[0 if not is_peak(ts) else 1] += step
        rows.append((t.get("wave", ""), t["id"], t.get("complexity", ""), i, o, c, steps, cny))
        totals = [totals[0] + i, totals[1] + o, totals[2] + c, totals[3] + cny, totals[4] + steps]
    print(f"{'wave':<5}{'task':<6}{'cx':>3}{'input':>11}{'output':>10}{'cache_hit':>13}{'calls':>7}{'CNY':>8}")
    for w, tid, cx, i, o, c, n, cny in rows:
        print(f"{w!s:<5}{tid:<6}{cx!s:>3}{i:>11,}{o:>10,}{c:>13,}{n:>7}{cny:>8.2f}")
    print(f"{'':<5}{'total':<6}{'':>3}{totals[0]:>11,}{totals[1]:>10,}{totals[2]:>13,}{totals[4]:>7}{totals[3]:>8.2f}")
    if rows:
        print(f"平均每个任务 {totals[3] / len(rows):.2f} 元；缓存命中占 token {totals[2] / max(1, sum(totals[:3])):.0%}")
    if getattr(args, "by_day", False):
        print("\n按北京时间日期（对账用；账单还包括初审、应用自身调用等不在日志里的部分）")
        for day, (off, peak) in sorted(by_day.items()):
            print(f"  {day}  闲时 {off:6.2f}  高峰 {peak:6.2f}  合计 {off + peak:6.2f} 元")
    return 0


def cmd_dispatch(args) -> int:
    ctx = make_ctx(args, need_gh=True)
    ensure_main_guard(ctx.root)
    errors, _ = validate(ctx.data, ctx.root)
    if errors:
        print("tasks.yaml 没通过校验：\n" + "\n".join(f"- {e}" for e in errors))
        return 1
    if not args.dry_run and cleanup_merged(ctx.root, ctx.state, ctx.data["tasks"]):
        print("已清理合并过的 worktree。")
    only = {s.strip() for s in args.only.split(",")} if args.only else None
    tasks = [t for t in ctx.data["tasks"]
             if (only and t["id"] in only) or (not only and t["wave"] == args.wave)]
    if not tasks:
        print("没有匹配的任务。")
        return 1

    prs = pr_map(ctx.root) if ctx.use_gh else {}
    selected = []
    for t in tasks:
        tid = t["id"]
        pr = prs.get(f"task/{tid}")
        if pr and pr["state"] in ("OPEN", "MERGED") and not only:
            print(f"跳过 {tid}：已有 PR #{pr['number']}（{pr['state']}）。CI 或 review 有问题用 `pipe.py fix {tid}`。")
            continue
        missing = [d for d in t.get("depends_on") or []
                   if ctx.use_gh and (prs.get(f"task/{d}") or {}).get("state") != "MERGED"]
        if missing and not args.ignore_deps:
            print(f"跳过 {tid}：依赖 {', '.join(missing)} 还没合并进 {ctx.base}。")
            continue
        if ctx.use_gh and not ctx.state.get(tid).get("issue"):
            print(f"注意：{tid} 还没有 issue（先运行 `pipe.py issues` 才会自动关联）。")
        selected.append(t)

    print(f"\n模型：{ctx.model}　并行：{ctx.parallel}　基准：{ctx.base_ref}　推送/PR：{'是' if ctx.push else '否（本地模式）'}")
    print(f"worktree 目录：{ctx.worktree_root}")
    print("任务：" + (", ".join(f"{t['id']}" for t in selected) or "无"))
    if ctx.dry_run:
        for t in selected:
            print(f"\n===== {t['id']} 的 worker 提示词 =====\n{build_prompt(t, ctx.state.get(t['id']).get('issue'), ctx.base_ref)}")
        return 0
    if not selected:
        return 0
    preflight(ctx)
    if ctx.use_gh:
        ensure_labels(ctx.root, [t["wave"] for t in selected])

    results: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max(1, ctx.parallel)) as pool:
        futs = {pool.submit(run_task, ctx, t): t["id"] for t in selected}
        for fut in as_completed(futs):
            results[futs[fut]] = fut.result()

    print("\n===== 结果 =====")
    for tid in sorted(results):
        print(f"  {tid}: {results[tid]}")
    ok = {"pr_open", "local_ok"}
    return 0 if all(r in ok for r in results.values()) else 1


def cmd_fix(args) -> int:
    ctx = make_ctx(args, need_gh=True)
    task = task_by_id(ctx, args.task)
    tid = task["id"]
    st = ctx.state.get(tid)
    pr = st.get("pr") or (pr_map(ctx.root).get(f"task/{tid}") or {}).get("number")
    if not pr:
        sys.exit(f"{tid} 还没有 PR。用 `pipe.py dispatch --only {tid}`。")
    wt = ensure_worktree(ctx, tid)
    feedback = collect_pr_feedback(ctx, tid, pr)
    if not feedback:
        print(f"PR #{pr} 没有失败的 CI，也没有新的 review 意见。")
        return 0
    gate = work_until_green(ctx, task, wt, render_feedback([feedback], ctx.base_ref), ctx.max_rounds)
    if gate.status == "blocked":
        report_blocked(ctx, task, gate.blocked_text)
        return 1
    if gate.status != "ok":
        print(f"返工后本地门禁仍未通过，没有推送。worktree：{wt}")
        return 1
    run(["git", "push", "--force-with-lease", ctx.remote, f"task/{tid}"], cwd=wt)
    print(f"已推送修复到 PR #{pr}。")
    if ctx.wait_ci:
        return 0 if ci_loop(ctx, task, wt, pr) != "fail" else 1
    return 0


def cmd_status(args) -> int:
    root = main_root()
    data = load_tasks(root)
    state = State(root)
    prs = pr_map(root) if gh_available(root) else {}
    rows = []
    for t in sorted(data["tasks"], key=lambda t: (t.get("wave", 0), str(t.get("id")))):
        tid = t["id"]
        st = state.get(tid)
        pr = prs.get(f"task/{tid}")
        rows.append([
            str(t.get("wave")), tid, str(t.get("title", ""))[:28],
            f"#{st['issue']}" if st.get("issue") else "-",
            f"#{pr['number']}" if pr else "-",
            (pr["state"].lower() + ("(draft)" if pr.get("isDraft") else "")) if pr else "-",
            ci_summary(pr.get("statusCheckRollup")) if pr else "-",
            st.get("result") or "-",
        ])
    header = ["wave", "id", "标题", "issue", "PR", "PR状态", "CI", "本地结果"]
    widths = [max(len(r[i]) for r in rows + [header]) for i in range(len(header))]
    for r in [header] + rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)))
    if prs:
        print()
        for w in sorted({t["wave"] for t in data["tasks"]}):
            ids = [t["id"] for t in data["tasks"] if t["wave"] == w]
            merged = sum(1 for i in ids if (prs.get(f"task/{i}") or {}).get("state") == "MERGED")
            note = "，可以派下一波" if merged == len(ids) else ""
            print(f"wave {w}: {merged}/{len(ids)} 已合并{note}")
    return 0


HEAVY_DIRS = (".venv", "node_modules", ".mypy_cache", ".ruff_cache", ".pytest_cache", "dist", ".vite")


def slim_worktree(wt: Path) -> None:
    """Drop rebuildable dirs (venv, node_modules, caches) once the gate is green; the branch keeps the work."""
    for name in HEAVY_DIRS:
        for d in wt.rglob(name):
            if d.is_dir() and ".git" not in d.parts:
                shutil.rmtree(d, ignore_errors=True)


def merged_locally(root: Path, branch: str, base: str = "main") -> bool:
    r = subprocess.run(["git", "merge-base", "--is-ancestor", branch, base], cwd=root, capture_output=True)
    return r.returncode == 0


def cleanup_merged(root: Path, state: State, tasks: list[dict], everything: bool = False) -> int:
    prs = pr_map(root) if gh_available(root) else {}
    removed = 0
    for t in tasks:
        tid = t["id"]
        wt = state.get(tid).get("worktree")
        if not wt or not Path(wt).exists():
            continue
        merged = (prs.get(f"task/{tid}") or {}).get("state") == "MERGED" or merged_locally(root, f"task/{tid}")
        if merged or everything:
            git(["worktree", "remove", "--force", wt], root, check=False)
            if Path(wt).exists():
                shutil.rmtree(wt, ignore_errors=True)
            git(["branch", "-D", f"task/{tid}"], root, check=False)
            state.update(tid, worktree=None)
            removed += 1
            print(f"已删除 {tid} 的 worktree" + ("（已合并）" if merged else ""))
    git(["worktree", "prune"], root, check=False)
    return removed


def cmd_cleanup(args) -> int:
    root = main_root()
    cleanup_merged(root, State(root), load_tasks(root)["tasks"], everything=args.all)
    return 0


def cmd_doctor(args) -> int:
    root = main_root()
    ok = True

    def check(name, good, hint=""):
        nonlocal ok
        ok &= bool(good)
        print(f"{'✓' if good else '✗'} {name}" + ("" if good else f"\n    → {hint}"))

    check("git", has_cmd("git"), "xcode-select --install 或 brew install git")
    check("make", has_cmd("make"), "xcode-select --install")
    check("gh 已安装", has_cmd("gh"), "brew install gh")
    if has_cmd("gh"):
        check("gh 已登录", run(["gh", "auth", "status"], cwd=root, check=False).returncode == 0, "gh auth login")
    remotes = git(["remote", "-v"], root, check=False)
    check("origin 指向 GitHub", "github.com" in remotes, "gh repo create <名字> --private --source . --push")
    check("opencode 已安装", has_cmd("opencode"), "npm install -g opencode-ai")
    model = read_model(root)
    print(f"  模型（opencode.json）：{model}")
    if has_cmd("opencode"):
        auth = run(["opencode", "auth", "list"], cwd=root, check=False).stdout.lower()
        has_key = "deepseek" in auth or bool(os.environ.get("DEEPSEEK_API_KEY"))
        check("DeepSeek 凭据", has_key, "opencode auth login（选 DeepSeek，粘贴 key）")
        if args.ping and has_key:
            r = run(["opencode", "run", "-m", model, "Reply with exactly one word: connected"],
                    cwd=root, check=False, timeout=180)
            check("DeepSeek 连通", "connected" in r.stdout.lower(), tail(r.stdout, 15))
    mk = root / "Makefile"
    configured = mk.exists() and "尚未配置" not in mk.read_text(encoding="utf-8")
    print(f"{'✓' if configured else '·'} Makefile test/lint " + ("已配置" if configured else "尚未配置（阶段 3 由 Claude 填写，派发前必须完成）"))
    has_tasks = (root / TASKS_FILE).exists()
    print(f"{'✓' if has_tasks else '·'} {TASKS_FILE} " + ("存在" if has_tasks else "尚未生成（阶段 5）"))
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="pipe.py", description="agent-pipeline 调度器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("doctor", help="检查本机环境")
    p.add_argument("--ping", action="store_true", help="实际调用一次 DeepSeek")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("validate", help="校验 planning/tasks.yaml")
    p.set_defaults(fn=cmd_validate)

    p = sub.add_parser("issues", help="为每个任务建 GitHub issue（可重复运行）")
    p.add_argument("--wave", type=int)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_issues)

    def worker_opts(p):
        p.add_argument("--model", help=f"覆盖模型，默认读 opencode.json（{DEFAULT_MODEL}）")
        p.add_argument("--runner", choices=["opencode", "claude"],
                       help="worker 外壳：opencode（默认）或 claude（Claude Code 调 DeepSeek 的 Anthropic 兼容接口）")
        p.add_argument("--max-rounds", type=int, help="本地门禁不过时最多返工几轮（默认 2）")
        p.add_argument("--ci-rounds", type=int, help="CI 失败时最多返工几轮（默认 2）")
        p.add_argument("--timeout", type=float, help="单次 worker 运行超时（分钟，默认 45）")
        p.add_argument("--wait-ci", action="store_true", help="开 PR 后等 CI，失败自动送回 worker")
        p.add_argument("--no-pr", action="store_true", help="本地模式：不推送、不开 PR")

    p = sub.add_parser("dispatch", help="并行派发一个波次的任务")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--wave", type=int)
    g.add_argument("--only", help="只派这些任务，逗号分隔，例如 T03,T05")
    p.add_argument("--parallel", type=int, help="同时运行的 worker 数（默认 3；worker 只等模型 API、开发中只跑单元测试，可以等于本波任务数，上百也行）")
    p.add_argument("--gate-parallel", type=int, help="同时跑门禁（make ci）的数量，默认 3；受 CPU/内存/Docker 限制")
    p.add_argument("--restart", action="store_true", help="丢弃已有 worktree 和会话，从头开始")
    p.add_argument("--ignore-deps", action="store_true", help="不检查依赖是否已合并")
    p.add_argument("--dry-run", action="store_true", help="只打印计划和提示词")
    worker_opts(p)
    p.set_defaults(fn=cmd_dispatch)

    p = sub.add_parser("fix", help="把 PR 的 CI 失败和 review 意见送回 worker 修")
    p.add_argument("task")
    worker_opts(p)
    p.set_defaults(fn=cmd_fix)

    p = sub.add_parser("cost", help="按任务统计 DeepSeek token 用量和费用（人民币标价，含高峰/闲时）")
    p.add_argument("--by-day", action="store_true", help="按北京时间日期汇总，用来和 DeepSeek 账单对账")
    p.set_defaults(fn=cmd_cost)

    p = sub.add_parser("status", help="查看所有任务的 issue / PR / CI 状态")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("cleanup", help="删除已合并任务的 worktree")
    p.add_argument("--all", action="store_true", help="删除所有任务的 worktree（包括未合并的）")
    p.set_defaults(fn=cmd_cleanup)

    p = sub.add_parser("check-paths", help="检查分支改动是否越界（CI 用）")
    p.add_argument("--branch", help="分支名，例如 task/T01")
    p.add_argument("--task", help="直接指定任务 id")
    p.add_argument("--base", required=True, help="对比基准，例如 origin/main")
    p.add_argument("--tasks-ref", help="从哪个 ref 读 tasks.yaml（默认同 --base，防止 PR 自己改任务定义）")
    p.set_defaults(fn=cmd_check_paths)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
