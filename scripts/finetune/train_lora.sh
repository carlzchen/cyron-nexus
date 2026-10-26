#!/usr/bin/env bash
# Train a LoRA adapter for the extraction model on Apple Silicon (mlx-lm, not part of CI).
#
#   uv pip install "mlx-lm>=0.28"          # user-local optional tool; does not change uv.lock
#   uv run --all-packages --frozen python scripts/finetune/build_dataset.py --out-dir finetune-data
#   ./scripts/finetune/train_lora.sh
#
# Every knob can be overridden from the environment, e.g.
#   ITERS=1200 NUM_LAYERS=16 BATCH_SIZE=2 ./scripts/finetune/train_lora.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$REPO_ROOT"

CONFIG="${CONFIG:-$SCRIPT_DIR/config.yaml}"
DATA_DIR="${DATA_DIR:-finetune-data}"
ADAPTER_PATH="${ADAPTER_PATH:-$DATA_DIR/adapters}"
MODEL="${MODEL:-mlx-community/Qwen3-1.7B-4bit}"
BATCH_SIZE="${BATCH_SIZE:-1}"
NUM_LAYERS="${NUM_LAYERS:-8}"
MAX_SEQ_LENGTH="${MAX_SEQ_LENGTH:-2048}"
ITERS="${ITERS:-600}"

# Prefer the project venv (where `uv pip install mlx-lm` puts the package); fall back to python3.
if [[ -z "${PYTHON:-}" ]]; then
  if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
    PYTHON="$REPO_ROOT/.venv/bin/python"
  else
    PYTHON="python3"
  fi
fi

if [[ ! -f "$DATA_DIR/train.jsonl" || ! -f "$DATA_DIR/valid.jsonl" ]]; then
  echo "missing $DATA_DIR/train.jsonl or valid.jsonl; run build_dataset.py first" >&2
  exit 1
fi

if ! "$PYTHON" -c "import mlx_lm" >/dev/null 2>&1; then
  echo "mlx-lm is not installed for $PYTHON." >&2
  echo "Install the optional user-local tool first:  uv pip install 'mlx-lm>=0.28'" >&2
  exit 1
fi

mkdir -p "$ADAPTER_PATH"

echo "training $MODEL -> $ADAPTER_PATH (iters=$ITERS, layers=$NUM_LAYERS, batch=$BATCH_SIZE)"
echo "data=$DATA_DIR config=$CONFIG"

"$PYTHON" -m mlx_lm lora \
  --config "$CONFIG" \
  --model "$MODEL" \
  --data "$DATA_DIR" \
  --adapter-path "$ADAPTER_PATH" \
  --batch-size "$BATCH_SIZE" \
  --num-layers "$NUM_LAYERS" \
  --max-seq-length "$MAX_SEQ_LENGTH" \
  --iters "$ITERS" \
  --train

echo "adapter written to $ADAPTER_PATH"
echo "next: scripts/finetune/eval.py $DATA_DIR/test.jsonl --base-url http://127.0.0.1:8080/v1"
