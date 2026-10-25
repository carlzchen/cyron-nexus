#!/usr/bin/env bash
# 检查 Mac 上需要的工具，缺什么就告诉你怎么装（不会自动安装）。
set -u
missing=0

need() {
  local cmd="$1" hint="$2"
  if command -v "$cmd" >/dev/null 2>&1; then
    printf "✓ %-10s %s\n" "$cmd" "$("$cmd" --version 2>/dev/null | head -1)"
  else
    printf "✗ %-10s 安装：%s\n" "$cmd" "$hint"
    missing=1
  fi
}

need git      "xcode-select --install"
need make     "xcode-select --install"
need gh       "brew install gh && gh auth login"
need node     "brew install node"
need uv       "brew install uv"
need claude   "见 Anthropic 官方 Claude Code 安装说明"
need opencode "npm install -g opencode-ai"

if command -v gh >/dev/null 2>&1 && ! gh auth status >/dev/null 2>&1; then
  echo "✗ gh 没有登录：gh auth login"
  missing=1
fi

if command -v opencode >/dev/null 2>&1; then
  if opencode auth list 2>/dev/null | grep -qi deepseek; then
    echo "✓ OpenCode 里已有 DeepSeek 凭据"
  else
    echo "✗ OpenCode 里还没有 DeepSeek 凭据：opencode auth login（选 DeepSeek，粘贴 API key）"
    missing=1
  fi
fi

echo
if [ "$missing" = 0 ]; then
  echo "工具齐了。接着运行：uv run pipeline/pipe.py doctor --ping"
else
  echo "按上面的提示补齐后再运行一次。"
fi
exit "$missing"
