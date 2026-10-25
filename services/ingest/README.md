# nexus-ingest

交易所采集。`adapters/<exchange>.py` 实现 `Collector` 协议（search、get_issuer、list_files、download）。录制的接口响应放 `tests/fixtures/<exchange>/`。

- 契约：见 `planning/architecture.md` 第 6 节对应行。
- 分层：routers → service → repo / adapters（architecture.md 第 2 节）。
