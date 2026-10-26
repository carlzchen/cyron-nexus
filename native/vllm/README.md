# 本地 vLLM（Qwen3-1.7B）— 私有资料专用

私有资料**只能**走本机模型（spec US-23 AC3、architecture.md 4.7）。本目录提供 vllm-metal
（MLX 后端）的启动脚本和说明；`nexus_common.llm` 的 `data_class: private` 路由固定指向它。

| 项 | 值 |
|---|---|
| 服务 | vllm-metal（vLLM 的 MLX 后端，Apple Silicon） |
| 底座 | `mlx-community/Qwen3-1.7B-4bit` |
| 端口 | `127.0.0.1:8200`（OpenAI 兼容，路径前缀 `/v1`） |
| 对外模型名 | `nexus-qwen3-1.7b-extract`（LiteLLM 里写作 `openai/nexus-qwen3-1.7b-extract`） |
| 路由表 | `packages/nexus-common/src/nexus_common/llm/routes.yaml` 的 `purposes.<purpose>.private` |

## 安装与启动

```bash
brew install vllm-project/vllm-metal/vllm-metal

# 底座（M3）：Qwen3-1.7B 4bit
./native/vllm/serve.sh
```

`serve.sh` 用环境变量覆盖默认值：

| 变量 | 默认 | 说明 |
|---|---|---|
| `VLLM_PORT` | `8200` | 只监听 `127.0.0.1` |
| `VLLM_MODEL` | `mlx-community/Qwen3-1.7B-4bit` | 4bit 底座（MLX 模型目录或 HF repo） |
| `VLLM_SERVED_MODEL_NAME` | `nexus-qwen3-1.7b-extract` | 必须与 `routes.yaml` 的 private `model` 去掉 `openai/` 前缀后一致 |
| `VLLM_MAX_MODEL_LEN` | `8192` | 上下文长度；private 切片预算 3k 输入 + 2k 输出 |
| `VLLM_LORA_DIR` | 空 | LoRA adapter 目录（含 `adapter_config.json`）；为空则只跑底座 |
| `VLLM_LORA_NAME` | `nexus-qwen3-1.7b-lora` | adapter 在 `/v1/models` 里的名字 |
| `VLLM_API_KEY` | 空 | 需要校验时设为 `NEXUS_SERVICE_TOKEN` 的值（LiteLLM 以它作为 api_key） |

健康检查：

```bash
curl -s http://127.0.0.1:8200/v1/models
```

`nexus_common.config.Settings` 对应：

```bash
NEXUS_VLLM_URL=http://localhost:8200/v1
NEXUS_VLLM_MODEL=nexus-qwen3-1.7b-extract
```

## 加载 LoRA adapter（M4）

微调产物是 MLX QLoRA adapter，挂在同一个 4bit 底座上，**不要**重新量化底座（训练/推理量化必须一致，
spec 18）。把 adapter 目录（`adapters.safetensors` + `adapter_config.json`）准备好后：

```bash
VLLM_LORA_DIR=/absolute/path/to/adapters/nexus-qwen3-1.7b-extract \
VLLM_LORA_NAME=nexus-qwen3-1.7b-extract \
./native/vllm/serve.sh
```

vLLM 会以 `--enable-lora --lora-modules <name>=<dir>` 加载；adapter 缺少 `adapter_config.json` 时脚本直接
失败（避免起一个没有权重的 adapter）。加载后用 `curl http://127.0.0.1:8200/v1/models` 确认该名字出现。
`routes.yaml` 的 private 路由**不随 adapter 更换而改**：对外模型名始终是
`nexus-qwen3-1.7b-extract`，换 adapter 只重启服务。

## 没装 vllm-metal 时的降级（重要）

- **公开资料**照常：`data_class: public` 路由的 primary 是 DeepSeek（经 LiteLLM）。
- **私有资料不能处理**：`complete_json` 的 private 路由连接失败 / 熔断打开时抛
  `NexusError("LOCAL_MODEL_UNAVAILABLE")`（HTTP 503，L4），**绝不回退 DeepSeek**。
  机构管理员在 `org_settings.allow_cloud_llm_for_private=true` 时才允许 private 走 public 路由；
  `NEXUS_LOCAL_MODEL_REQUIRED=true` 时即使开了这个开关也只允许本地。
- 任务侧表现为等待/失败，不会把私有内容发到云端；日志和 Langfuse 只记录元数据（不含 prompt 原文）。

没有 Metal 时的替代（仅用于公开资料的本地降级，不能满足私有资料的合规要求）：
`mlx_lm.server` 也可提供 OpenAI 兼容接口，但本项目默认按上面的 vllm-metal 验证。

## 排障

| 现象 | 处理 |
|---|---|
| `vllm: command not found` | `brew install vllm-project/vllm-metal/vllm-metal`，或按上一节降级 |
| 8200 被占用 | `lsof -nP -iTCP:8200 -sTCP:LISTEN`，停掉旧进程或改 `VLLM_PORT`（同时改 `NEXUS_VLLM_URL`） |
| `LOCAL_MODEL_UNAVAILABLE` 但进程在跑 | 检查 `NEXUS_VLLM_URL` 是否指向 `/v1`、`/v1/models` 是否返回 `nexus-qwen3-1.7b-extract` |
| 输出被截断 | 降低 private 路由的 `max_output_tokens` 或把 `batch_max_slices` 调小 |
