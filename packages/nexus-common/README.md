# nexus-common

共享基础设施（architecture.md 第 4 节）。**服务不得自行实现这里已有的能力。**

| 模块 | 归属 | 内容 |
|---|---|---|
| `config` | 规划者（已实现） | `Settings` / `get_settings()`，全部 `NEXUS_*` 环境变量 |
| `errors` | 规划者（已实现） | `NexusError`、`TransientError`、错误码 |
| `context` | 规划者（已实现） | trace_id、org_id、actor、project_id、task_id 的 contextvars；`task_context()` |
| `http` | 规划者（已实现 `create_service_app`、错误处理）；worker（`client()`，任务 common-resilience） | |
| `observability.metrics` | 规划者（已实现） | 预定义 Prometheus 指标 |
| `observability.logging` | worker（common-observability） | `setup_logging`、`redact` |
| `db.migrate` | 规划者（已实现） | 迁移 runner |
| `db` | worker（common-db） | `session_scope`、`Repository` |
| `models` | 规划者（生成） | 全部 ORM 模型，worker 不改 |
| `auth` | 规划者（`Principal` 等定义）；worker（common-auth） | JWT 校验、dev token、FastAPI 依赖、Principal 头编码 |
| `resilience`、`locks`、`degrade` | worker（common-resilience） | 熔断、重试、限流、锁、降级 |
| `storage`、`crypto` | worker（common-storage） | MinIO、AES-GCM、HMAC |
| `llm`（`routes.yaml` 规划者） | worker（common-llm） | `complete_json`、`count_tokens`、`chunk_budget`、`FakeLLM` |
| `celery_app` | 规划者（已实现） | Celery 应用与队列、死信配置 |
| `tasks`、`projects` | worker（common-tasks） | 任务幂等（begin/finish/fail）、`run_step(s)`、项目状态机 |
| `testing.fixtures` | 规划者（已实现） | testcontainers fixtures |

worker 实现时**不得修改函数签名和 docstring 中约定的行为**；发现签名不够用 → 写 `.pipeline/blocked.md`。
