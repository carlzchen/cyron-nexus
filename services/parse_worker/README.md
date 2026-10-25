# nexus-parse-worker

解析 Celery worker：文本层降级链 MinerU→Docling→PyMuPDF；章节树（书签优先）与 kind 分类；表格；检索切片（约 500 tokens，jieba 分词，bge-m3 向量）。

- 契约：见 `planning/architecture.md` 第 6 节对应行。
- 分层：routers → service → repo / adapters（architecture.md 第 2 节）。
