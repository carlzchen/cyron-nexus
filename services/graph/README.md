# nexus-graph

Neo4j 建图与查询；PG graph_edges 快照用于 L3 降级（递归 CTE，≤2 跳）。启动时执行 `neo4j/constraints.cypher`。

- 契约：见 `planning/architecture.md` 第 6 节对应行。
- 分层：routers → service → repo / adapters（architecture.md 第 2 节）。
