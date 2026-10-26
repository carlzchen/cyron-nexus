#!/usr/bin/env bash
# Start the local Qwen3-1.7B (4bit) model with vllm-metal for private data (task T32).
# OpenAI-compatible on 127.0.0.1:8200 by default. See native/vllm/README.md.
set -euo pipefail

PORT="${VLLM_PORT:-8200}"
MODEL="${VLLM_MODEL:-mlx-community/Qwen3-1.7B-4bit}"
SERVED_MODEL_NAME="${VLLM_SERVED_MODEL_NAME:-nexus-qwen3-1.7b-extract}"
MAX_MODEL_LEN="${VLLM_MAX_MODEL_LEN:-8192}"
LORA_DIR="${VLLM_LORA_DIR:-}"
LORA_NAME="${VLLM_LORA_NAME:-nexus-qwen3-1.7b-lora}"
API_KEY="${VLLM_API_KEY:-}"

if ! command -v vllm >/dev/null 2>&1; then
    cat >&2 <<'EOF'
error: vllm (vllm-metal) is not installed.

Install it with:
    brew install vllm-project/vllm-metal/vllm-metal

Without the local model public documents still go to DeepSeek, but private data
cannot be processed: nexus_common.llm raises LOCAL_MODEL_UNAVAILABLE (L4) and
never falls back to the cloud. See native/vllm/README.md.
EOF
    exit 127
fi

if [[ -n "${LORA_DIR}" && ! -f "${LORA_DIR}/adapter_config.json" ]]; then
    echo "error: VLLM_LORA_DIR=${LORA_DIR} has no adapter_config.json; refusing to start an empty adapter" >&2
    exit 2
fi

args=(
    serve "${MODEL}"
    --host 127.0.0.1
    --port "${PORT}"
    --served-model-name "${SERVED_MODEL_NAME}"
    --max-model-len "${MAX_MODEL_LEN}"
)

if [[ -n "${LORA_DIR}" ]]; then
    args+=(--enable-lora --lora-modules "${LORA_NAME}=${LORA_DIR}")
fi

if [[ -n "${API_KEY}" ]]; then
    args+=(--api-key "${API_KEY}")
fi

echo "starting vllm: model=${MODEL} served=${SERVED_MODEL_NAME} port=${PORT} lora=${LORA_DIR:-none}" >&2
exec vllm "${args[@]}"
