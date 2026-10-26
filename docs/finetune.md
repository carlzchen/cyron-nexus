# 微调抽取模型（Qwen3-1.7B LoRA，本机执行）

目标（spec §20、M4）：把 DeepSeek 抽取出的**已校验事实**蒸馏到本机的 Qwen3-1.7B 抽取模型，作为
DeepSeek 熔断/成本优化时的抽取降级路径（SC-3、SC-4）。训练和评测都**不在 CI 里跑**，CI 只跑
`tests/finetune/` 的纯函数单测。

## 0. 前置条件

| 项 | 要求 |
|---|---|
| 机器 | Apple Silicon（M 系列），16 GB 统一内存即可训练 1.7B-4bit LoRA |
| Python | 项目已有的 Python 3.12（`uv sync --all-packages`） |
| 数据库 | Postgres 已执行迁移，至少一个项目已完成抽取并校验通过 |
| 工具 | `mlx-lm`（**用户本机可选安装**，不写进 `uv.lock`，不参与 CI） |

```bash
uv pip install "mlx-lm>=0.28"
```

> 不要同时开 Docker Desktop 的 `full` profile、model-server 和训练：三者都会抢统一内存。
> 训练前建议 `make down` 或只保留 Postgres/Redis。

## 1. 构建数据集

```bash
uv run --all-packages --frozen python scripts/finetune/build_dataset.py \
  --out-dir finetune-data
```

从 `NEXUS_DATABASE_URL` 读 Postgres；需要临时改库时加 `--db-url postgresql+psycopg://...`。

脚本做的事：

1. 只取 `facts.verify_status in ('verified', 'verified_fuzzy')` 的事实（spec §11.2：未校验事实不参与规则，
   也不能当训练标签）。
2. 只取 `documents.org_id IS NULL` 的公开文档。**含私有资料的文档整份排除**，避免把银行流水、合同、
   走访记录带进可外传的训练集。
3. 用事实所在文档的检索切片（`chunks`，含 `section_path`、页码、是否表格）作为输入切片。抽取切片本身
   不落库（`planning/data-model.md#chunks`），检索切片是库里最接近“事实所在原文”的切片。
4. 按 `prompts/extract/<kind>.v2.md` 的输入格式组装 chat 样本：

   ```json
   {"messages": [
     {"role": "system", "content": "<kind>.v2.md 全文"},
     {"role": "user", "content": "{\"fact_kind\":\"shareholder\",\"slices\":[{\"section_path\":\"...\",\"page_start\":6,\"page_end\":6,\"is_table\":true,\"text\":\"...\"}]}"},
     {"role": "assistant", "content": "{\"facts\":[{\"kind\":\"shareholder\",\"payload\":{...},\"quote\":\"...\",\"page_start\":6,\"page_end\":6}]}"}
   ], "meta": {"doc_id": "...", "fact_kind": "shareholder"}}
   ```

   assistant 同时按 `contracts/types/llm/extraction.schema.json` 和 `facts.schema.json#/$defs/<kind>`
   校验，不合规的标签会让脚本直接报错，而不是悄悄写进训练集。
5. **按文档**划分 train/valid/test（同一份文档只进一个集合，防泄漏），默认 80/10/10。文档数不足 3 个
   时脚本给出提示并返回非 0（至少一份文档做 test 才能评测）。

输出：

```
finetune-data/
  train.jsonl
  valid.jsonl
  test.jsonl
  manifest.json      # 样本数、文档名、prompt 版本、随机种子
```

没有任何已校验事实时，脚本输出“没有任何已校验事实（verify_status …）”并以退出码 2 结束。

可选参数：`--seed`、`--train-ratio/--valid-ratio/--test-ratio`、`--prompt-version`、`--min-docs`。

## 2. 训练 LoRA

```bash
./scripts/finetune/train_lora.sh
```

脚本以 `config.yaml` 为默认配置调用 `python -m mlx_lm lora`，并允许用环境变量覆盖：

```bash
ITERS=1200 NUM_LAYERS=16 BATCH_SIZE=2 MAX_SEQ_LENGTH=2048 ./scripts/finetune/train_lora.sh
```

16 GB 默认值：4bit 底座、`num_layers: 8`、`batch_size: 1`、`max_seq_length: 2048`、`grad_checkpoint: true`。
适配器写到 `finetune-data/adapters/`。

**大概多久**：M1 Pro / 16 GB，约 500–2,000 条训练样本、600 iters，通常 **40–90 分钟**；样本或 iters
翻倍时间大致线性增加。显存/内存峰值约 6–9 GB；如果被系统杀掉，先降 `MAX_SEQ_LENGTH` 或
`NUM_LAYERS`，再降 `BATCH_SIZE`（已经是 1 就只能减层/减长度）。

`iters` 的经验值：`训练样本数 × 2~3 / batch_size`。数据很少（< 200 条）时把 `iters` 降到 200–300，
否则容易记住训练集。

## 3. 挂到 OpenAI 兼容服务

### 3.1 mlx_lm.server（最省事，推荐先跑通）

```bash
python -m mlx_lm.server \
  --model mlx-community/Qwen3-1.7B-4bit \
  --adapter-path finetune-data/adapters \
  --host 127.0.0.1 --port 8080
```

### 3.2 vLLM（vllm-metal，spec M3/M4 的部署方式）

```bash
vllm serve mlx-community/Qwen3-1.7B-4bit \
  --host 127.0.0.1 --port 8080 \
  --enable-lora \
  --max-lora-rank 8 \
  --lora-modules extract-lora=finetune-data/adapters
```

底座必须和训练时一致（`mlx-community/Qwen3-1.7B-4bit`），否则量化方式不一致、效果会掉。若当前
vllm-metal 版本还不支持运行时 LoRA，可以先 fuse 再 serve：

```bash
python -m mlx_lm fuse \
  --model mlx-community/Qwen3-1.7B-4bit \
  --adapter-path finetune-data/adapters \
  --save-path finetune-data/fused
vllm serve finetune-data/fused --host 127.0.0.1 --port 8080
```

## 4. 在 test 集上评测

```bash
uv run --all-packages --frozen python scripts/finetune/eval.py finetune-data/test.jsonl \
  --base-url http://127.0.0.1:8080/v1 \
  --model extract-lora \
  --report finetune-data/eval-report.json
```

- `--base-url` 可以带 `/v1`，也可以只写 `http://127.0.0.1:8080`；脚本会补 `/v1/chat/completions`。
- 服务需要鉴权时用 `--api-key`（或环境变量 `NEXUS_EVAL_API_KEY`）。
- `--workers` 控制并发请求数，本机 1.7B 建议 2–4；`--limit` 可先抽 20 条冒烟。

指标：

| 指标 | 含义 |
|---|---|
| 每类事实 P/R/F1 | 预测与标签都按 `merge_key`（`<kind>:<subject>:<object>:<field-key>`）集合匹配，与抽取服务 map-reduce 的口径一致 |
| `json_valid_rate` | 输出能解析为 JSON 且满足 `extraction.schema.json` 的比例；**非法 JSON 直接记为该样本全错** |
| `verification_pass_rate` | 预测事实的 `quote` 在输入切片原文中逐字（NFKC、去空白后）出现的比例；OCR fuzzy 不在离线评测里重复实现 |
| `micro` / `macro` | 所有事实合并计算 / 各类 F1 的简单平均 |

对照 SC-3：DeepSeek 字段级 F1 目标 ≥ 0.85，微调 Qwen3-1.7B 与 DeepSeek 差距 ≤ 10 个点。达不到时优先
检查：训练集是否混入了 `unverified` 事实（脚本已过滤）、train/test 是否按公司隔离、底座是否与推理一致、
`iters` 是否过拟合。

## 5. 常见问题

| 现象 | 处理 |
|---|---|
| `mlx-lm is not installed` | `uv pip install "mlx-lm>=0.28"`（只装进本机 venv，不改 `uv.lock`） |
| 训练内存不够被 kill | 降 `MAX_SEQ_LENGTH`、再降 `NUM_LAYERS`；关掉 model-server/Docker |
| `valid.jsonl` 为空 | 公开文档少于 3 个，`build_dataset.py` 已返回非 0；补齐文档或合并项目资料 |
| 评测 JSON 合法率低 | 检查服务是否截断输出（`--max-tokens`）、system prompt 是否来自同一版本 `<kind>.v2.md` |
| 只覆盖部分事实类型 | 训练集中某类事实太少；先补该章节的招股书/问询回复，再重建数据集 |

数据合规：训练数据只来自公开文档；私有资料文档被整份排除。不要把 `finetune-data/` 提交到仓库或上传到
云端。`scripts/finetune/` 下的代码和 `tests/finetune/` 单测会进 CI，训练与真实数据不会。
