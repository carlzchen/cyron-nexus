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

/** Message keys (not copy): render through `t()` so every display language works. */
export const LEVEL_LABELS: Record<number, string> = {
  0: "system.level_0",
  1: "system.level_1",
  2: "system.level_2",
  3: "system.level_3",
  4: "system.level_4",
};

type BreakerStatus = DegradeState["breakers"][string];

export const BREAKER_META: Record<BreakerStatus, { label: string; color: string }> = {
  closed: { label: "system.breaker_closed", color: "green" },
  open: { label: "system.breaker_open", color: "red" },
  half_open: { label: "system.breaker_half_open", color: "orange" },
};

export const MODEL_KIND_LABELS: Record<ModelVersion["kind"], string> = {
  base_chat: "system.kind_base_chat",
  lora_adapter: "system.kind_lora_adapter",
  embedding: "system.kind_embedding",
  reranker: "system.kind_reranker",
};

export const MODEL_PROVIDER_LABELS: Record<ModelVersion["provider"], string> = {
  vllm: "system.provider_vllm",
  deepseek: "system.provider_deepseek",
  model_server: "system.provider_model_server",
};

export const MODEL_STATUS_META: Record<ModelVersion["status"], { label: string; color: string }> = {
  available: { label: "system.model_status_available", color: "green" },
  unavailable: { label: "system.model_status_unavailable", color: "red" },
  disabled: { label: "system.model_status_disabled", color: "default" },
};

export const ROUTE_PURPOSE_LABELS: Record<ModelRoute["purpose"], string> = {
  extract: "system.purpose_extract",
  qa: "system.purpose_qa",
  draft: "system.purpose_draft",
  map_columns: "system.purpose_map_columns",
};

export const DATA_CLASS_LABELS: Record<ModelRoute["data_class"], string> = {
  public: "system.data_class_public",
  private: "system.data_class_private",
};

export const TRIGGER_LABELS: Record<DegradeEvent["trigger"], string> = {
  auto: "system.trigger_auto",
  manual: "system.trigger_manual",
  fault_injection: "system.trigger_fault_injection",
};

export const PROVIDER_LABELS: Record<ProviderQuota["provider"], string> = {
  qcc_mcp: "system.provider_qcc_mcp",
  tianyancha_mcp: "system.provider_tianyancha_mcp",
  akshare: "system.provider_akshare",
  gleif: "system.provider_gleif",
  document: "system.provider_document",
  fixture: "system.provider_fixture",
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
  off: "system.fault_mode_off",
  timeout: "system.fault_mode_timeout",
  error: "system.fault_mode_error",
  circuit_open: "system.fault_mode_circuit_open",
  slow: "system.fault_mode_slow",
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
