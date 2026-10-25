# nexus-gateway

对外 API（contracts/openapi.yaml）。鉴权依赖 `nexus_common.auth.principal`；所有项目级路由先调用 `authz.authorize`。只读查询可直接用 nexus_common.db；写操作调用所属服务（clients.py）。

- 契约：见 `planning/architecture.md` 第 6 节对应行。
- 分层：routers → service → repo / adapters（architecture.md 第 2 节）。
