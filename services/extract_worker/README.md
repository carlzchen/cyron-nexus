# nexus-extract-worker

抽取与实体消解。prompt 在 `prompts/extract/<kind>.v<N>.md`。抽取切片按 `nexus_common.llm.chunk_budget` 现切；map-reduce 合并；引用逐字校验（规范化空白、全半角）。

- 契约：见 `planning/architecture.md` 第 6 节对应行。
- 分层：routers → service → repo / adapters（architecture.md 第 2 节）。
