# Constitution（不可违反的规则，所有 worker 必读）

1. Python 3.12；只用 uv.lock / web/package-lock.json 已锁定的依赖；不改依赖清单。
2. 只改自己任务的 owned_paths；只在自己的 worktree 里用相对路径工作；不在 main 上提交。
3. 契约是法律：路径、字段、类型、错误码完全照 contracts/；错误一律 `NexusError`，错误码只能用 ErrorCode 枚举里的。
4. 数据库只经 `nexus_common.db.session_scope` / `Repository`；机构数据用 `session_scope(org_id)`，公开文档处理用 `session_scope(None)`；绝不绕过 RLS。
5. LLM 只经 `nexus_common.llm.complete_json`；测试只用 FakeLLM；CI 不联网（外部 HTTP 用 respx）。
6. 金额、比例用 `Decimal`（JSON 里是字符串），禁止 float；时间一律带时区 UTC。
7. 子资源必须属于路径里的项目，否则返回 *_NOT_FOUND（不泄露存在性）。
8. 私有数据：不记日志、不发云端模型（除非机构开启）、对象放 private-<org> 桶。
9. 先写失败的测试；每条验收标准和边界条件都有测试；需要容器的测试标 `@pytest.mark.integration`，只用共享 fixture。
10. 日志用 loguru，不用 print；不记录文档原文和个人信息。
