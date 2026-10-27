/** Display helpers and constants for the system-health page (task T49). */
import type { Schemas } from "@/api/client";

export type DegradeEvent = Schemas["DegradeEvent"];
export type DegradeState = Schemas["DegradeState"];
export type ModelVersion = Schemas["ModelVersion"];
export type ModelRoute = Schemas["ModelRoute"];

export const MAX_VISIBLE_EVENTS = 50;
export const QUOTA_WARNING_RATIO = 0.2;

/**
 * Provider quota is served by the registry service under
 * `contracts/internal.yaml#/paths/~1internal~1registry~1quota`. The public
 * gateway schema has no quota endpoint, so mirror `ProviderQuota` locally
 * instead of widening `contracts/ts/api.d.ts`.
 */
export type ProviderQuota = {
  provider: "qcc_mcp" | "tianyancha_mcp" | "akshare" | "gleif" | "document" | "fixture";
  remaining: number;
  quota: number;
  used_today?: number;
  reset_at: string;
  degraded?: boolean;
};

export type QuotaReport = {
  providers: ProviderQuota[];
};

export const LEVEL_COLORS: Record<number, string> = {
  0: "default",
  1: "blue",
  2: "orange",
  3: "red",
  4: "magenta",
};

export const LEVEL_LABELS: Record<number, string> = {
  0: "正常",
  1: "轻度降级",
  2: "中度降级",
  3: "重度降级",
  4: "严重降级",
};

type BreakerStatus = DegradeState["breakers"][string];

export const BREAKER_META: Record<BreakerStatus, { label: string; color: string }> = {
  closed: { label: "closed（正常）", color: "green" },
  open: { label: "open（熔断）", color: "red" },
  half_open: { label: "half_open（半开）", color: "orange" },
};

export const MODEL_KIND_LABELS: Record<ModelVersion["kind"], string> = {
  base_chat: "底座对话模型",
  lora_adapter: "LoRA adapter",
  embedding: "Embedding",
  reranker: "Reranker",
};

export const MODEL_PROVIDER_LABELS: Record<ModelVersion["provider"], string> = {
  vllm: "vLLM（本地）",
  deepseek: "DeepSeek（云端）",
  model_server: "model_server（本地）",
};

export const MODEL_STATUS_META: Record<ModelVersion["status"], { label: string; color: string }> = {
  available: { label: "可用", color: "green" },
  unavailable: { label: "不可用", color: "red" },
  disabled: { label: "已停用", color: "default" },
};

export const ROUTE_PURPOSE_LABELS: Record<ModelRoute["purpose"], string> = {
  extract: "抽取",
  qa: "问答",
  draft: "底稿生成",
  map_columns: "列映射",
};

export const DATA_CLASS_LABELS: Record<ModelRoute["data_class"], string> = {
  public: "公开资料",
  private: "私有资料",
};

export const TRIGGER_LABELS: Record<DegradeEvent["trigger"], string> = {
  auto: "自动触发",
  manual: "手动设置",
  fault_injection: "故障注入",
};

export const PROVIDER_LABELS: Record<ProviderQuota["provider"], string> = {
  qcc_mcp: "企查查",
  tianyancha_mcp: "天眼查",
  akshare: "AKShare",
  gleif: "GLEIF",
  document: "文档解析",
  fixture: "测试 fixture",
};

/** Components accepted by `FaultInjectionCreate.component` (contract order). */
export const FAULT_COMPONENTS = [
  "deepseek",
  "vllm",
  "neo4j",
  "model_server",
  "mineru",
  "qcc_mcp",
  "tianyancha_mcp",
  "akshare",
  "gleif",
  "sse",
  "szse",
  "bse",
  "hkex",
] as const;

export type FaultComponent = (typeof FAULT_COMPONENTS)[number];

/** Modes accepted by `FaultInjectionCreate.mode` (contract order). */
export const FAULT_MODES = ["off", "timeout", "error", "circuit_open", "slow"] as const;

export type FaultMode = (typeof FAULT_MODES)[number];

export const FAULT_MODE_LABELS: Record<FaultMode, string> = {
  off: "关闭（off）",
  timeout: "超时（timeout）",
  error: "报错（error）",
  circuit_open: "熔断（circuit_open）",
  slow: "变慢（slow）",
};

/** Only vLLM and model_server run on this machine; deepseek is the cloud provider. */
export function isLocalProvider(provider: ModelVersion["provider"]): boolean {
  return provider === "vllm" || provider === "model_server";
}

export function sortEvents(events: DegradeEvent[]): DegradeEvent[] {
  return [...events].sort((left, right) => {
    const delta = Date.parse(right.at) - Date.parse(left.at);
    return Number.isNaN(delta) ? 0 : delta;
  });
}

/** Newest-first timeline slice plus whether older records were hidden. */
export function timelineEvents(events: DegradeEvent[]): {
  visible: DegradeEvent[];
  truncated: boolean;
} {
  const sorted = sortEvents(events);
  return {
    visible: sorted.slice(0, MAX_VISIBLE_EVENTS),
    truncated: sorted.length > MAX_VISIBLE_EVENTS,
  };
}

/**
 * Reasons that explain the level currently in force: the newest event per
 * component at that level. Older events for other levels are historical only.
 */
export function currentReasons(state: Pick<DegradeState, "level" | "events">): string[] {
  const seen = new Set<string>();
  const reasons: string[] = [];
  for (const event of sortEvents(state.events)) {
    if (event.level !== state.level || seen.has(event.component)) continue;
    seen.add(event.component);
    reasons.push(`${event.component}: ${event.reason}`);
  }
  return reasons;
}

export function quotaRatio(remaining: number, quota: number): number | null {
  if (!Number.isFinite(remaining) || !Number.isFinite(quota) || quota <= 0) return null;
  return remaining / quota;
}

export function isQuotaLow(remaining: number, quota: number): boolean {
  const ratio = quotaRatio(remaining, quota);
  return ratio !== null && ratio < QUOTA_WARNING_RATIO;
}

export function formatQuotaPercent(remaining: number, quota: number): string {
  const ratio = quotaRatio(remaining, quota);
  if (ratio === null) return "—";
  return `${Math.floor(Math.max(0, ratio) * 100)}%`;
}
