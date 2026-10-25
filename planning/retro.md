# 每波复盘

每波合并后写 3–5 行：出了什么问题、根因、改了什么（流程 / 契约 / AGENTS.md / pipe.py）。反复出现的问题提升为 AGENTS.md 的规则。

## 第 1 波（2026-10-25）
- 11/11 合并；5 个任务需要 1 轮返工；DeepSeek 费用约 5 美元（`pipe.py cost`）。
- 环境问题先于代码问题：opencode v2 CLI 变化导致首轮全部失败 → 派发前先 `doctor --ping` 并试跑 1 个任务。
- worker 越出 worktree 提交到 main → 钩子 + AGENTS.md 规则 0；每波后检查 `git reflog main`。
- 门禁漏判空 diff → 新增净改动和测试文件检查。
- 跨任务接缝（model_server 令牌）只有在合并时才暴露 → 审查时专门看"调用方发什么 / 被调方查什么"。
