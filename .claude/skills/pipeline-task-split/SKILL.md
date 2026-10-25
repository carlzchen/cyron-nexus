---
name: pipeline-task-split
description: 阶段 5：把评审通过的设计拆成可以并行派给 DeepSeek worker 的任务，生成 planning/tasks.yaml 和 UAT 清单；也用于 UAT 不通过或审查发现问题后追加新任务（变更模式）。
---

# 阶段 5：任务拆分

输出：`planning/tasks.yaml`、`planning/uat-checklist.md`。格式示例见 `pipeline/tasks.example.yaml`。

`tasks.yaml` 是派发脚本、GitHub issue 和 CI 唯一认的东西。每个 worker 只看得到自己那一条和仓库里的文件，看不到这段对话，也看不到其他 worker 在干什么。

## 拆分原则

1. **一个任务 = 一块独立的目录**。`owned_paths` 列出这个任务可以新增或修改的全部路径（目录以 `/` 结尾）。同一个 wave 里任意两个任务的 `owned_paths` 不能重叠，否则并行时会冲突。
2. **任务之间只通过契约交互**。如果 B 需要调用 A 的函数，这个函数的签名必须已经在 `contracts/` 或共享类型里定好；B 按签名写，测试里用 mock/fake。只有确实需要 A 的真实实现才用 `depends_on` 并放到后面的 wave。
3. **找出隐藏的共享文件**：路由注册、依赖注入容器、依赖清单（`pyproject.toml`、`package.json`）、全局配置、数据库 fixture。这些要么在阶段 3 骨架里预先写好（推荐：每个模块一个注册入口，骨架里已经挂好），要么交给一个专门的集成任务放在最后一个 wave。不要让两个任务都去改它们。
4. **大小**：一个 worker 一次会话能完成。经验值：1–5 个接口或 1 个模块，代码加测试几百行。太大就按接口或子功能再拆。
5. **测试文件属于任务自己**：`tests` 里列的测试文件必须在 `owned_paths` 里（validate 会警告）。
6. **wave 越少越好**。能放进 wave 1 的就放 wave 1；只有真正的依赖才往后推。
7. 受保护路径（`contracts/`、`db/migrations/`、`planning/`、`.github/`、`pipeline/`、`Makefile` 等）永远不能出现在 `owned_paths` 里。需要改它们的事是你自己的事，在派发之前做完。

## 每个任务的字段

```yaml
- id: T03                     # 字母开头，会变成分支名 task/T03；一旦派发永不改
  title: 订单创建接口
  wave: 1
  depends_on: []              # 只能依赖更早 wave 的任务
  owned_paths: [src/orders/, tests/orders/]
  allow_paths: []             # 额外允许改的单个文件，例如某个任务确实要加依赖时的 pyproject.toml
  refs:                       # worker 必须读的文件，尽量带锚点
    - contracts/openapi.yaml#/paths/~1orders/post
    - planning/data-model.md#orders
    - src/orders/README.md
  description: |
    要做什么，写到 worker 不需要猜的程度：哪些接口/函数、调用哪些已有的共享代码、
    数据怎么读写、错误怎么返回（引用契约里的错误码）。
  acceptance:                 # 每条都要能被一条测试验证
    - id: AC1
      given: 库存为 5 的商品
      when: POST /orders 购买 3 件
      then: 返回 201，库存变为 2，响应体符合 OrderResponse
  edge_cases:                 # 列出来，worker 才会测
    - 购买数量为 0 或负数 → 422 INVALID_QUANTITY
    - 两个请求同时买最后 1 件 → 只有一个成功，另一个 409 OUT_OF_STOCK
  tests:
    - tests/orders/test_create_order.py
```

写 `description` 时遵守 `CLAUDE.md` 里"写给 worker 的东西的标准"。worker 只会做字面上写了的事。

## 步骤

1. 重读 PRD、`planning/data-model.md`、架构文档、`contracts/`、`planning/review-board.md`。
2. 列出所有要实现的单元（接口、后台任务、页面、集成），按模块归组，确定每组的目录。
3. 画依赖：谁需要谁的真实实现。尽量通过契约 + fake 消除依赖。
4. 写 `planning/tasks.yaml`（顶层：`version: 1`、`project`、`base_branch: main`、`tasks`）。
5. 运行 `uv run pipeline/pipe.py validate`，把错误全部修掉，警告逐条确认。
6. 写 `planning/uat-checklist.md`：每条 user story 一节，写给"不懂代码的用户"按步骤操作的验收步骤和预期结果，标明对应的任务 id。
7. 交给用户时说明：一共几个任务、分几个 wave、每个 wave 能并行几个，以及接下来要运行的命令：

   ```bash
   uv run pipeline/pipe.py validate
   git add -A && git commit -m "plan: v1" && git push origin main
   uv run pipeline/pipe.py issues
   uv run pipeline/pipe.py dispatch --wave 1 --dry-run
   uv run pipeline/pipe.py dispatch --wave 1 --wait-ci
   ```

## 变更模式（UAT 不通过 / 审查发现问题 / worker 报 BLOCKED）

1. 先判断问题出在哪一层：
   - 需求理解错了 → 先改 PRD，再往下改。
   - 契约或数据模型缺/错 → 改 `contracts/`；数据库改动**新增**迁移文件（`0003_xxx.up.sql`），永远不改已合并的迁移。
   - 只是实现不对 → 不用改设计。
2. **只追加，不改历史**。已经派发过的任务 id、wave 不改。新任务用新 id（接着最大编号往下），放在新的 wave（当前最大 wave + 1）。新任务可以拥有之前任务的目录（跨 wave 重叠是允许的），在 `description` 里写清楚"修改 T03 实现的 xxx，原因是 UAT 第 N 条……"。
3. 如果是 worker 报 BLOCKED 的任务，修好契约后不需要新任务：告诉用户删掉那个 worktree 里的 `.pipeline/blocked.md`，再 `pipe.py dispatch --only <id>`。
4. 同样跑 validate、更新 `uat-checklist.md`，告诉用户提交并派发新 wave 的命令。
