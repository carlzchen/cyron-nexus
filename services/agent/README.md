# nexus-agent

LangGraph 编排（architecture.md 第 5 节）。图运行在 agent 队列的 Celery worker 中，checkpoint 存 Postgres（schema langgraph）。

- 契约：见 `planning/architecture.md` 第 6 节对应行。
- 分层：routers → service → repo / adapters（architecture.md 第 2 节）。
