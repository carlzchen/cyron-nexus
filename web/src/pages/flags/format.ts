import type { Schemas } from "@/api/client";

const SEVERITY_ORDER: Record<Schemas["Severity"], number> = {
  high: 0,
  medium: 1,
  low: 2,
  info: 3,
};

const SEVERITY_META: Record<Schemas["Severity"], { label: string; color: string }> = {
  high: { label: "高", color: "red" },
  medium: { label: "中", color: "orange" },
  low: { label: "低", color: "gold" },
  info: { label: "提示", color: "default" },
};

export function severityRank(severity: Schemas["Severity"]): number {
  return SEVERITY_ORDER[severity] ?? 99;
}

export function severityLabel(severity: Schemas["Severity"]): string {
  return SEVERITY_META[severity]?.label ?? severity;
}

export function severityColor(severity: Schemas["Severity"]): string {
  return SEVERITY_META[severity]?.color ?? "default";
}

/**
 * Turn a 0–1 decimal string (contract: numbers in graph props are decimal
 * strings) into a percentage without floating point rounding surprises.
 */
export function formatRatioPercent(value: unknown): string | null {
  if (typeof value === "number" && Number.isFinite(value)) value = String(value);
  if (typeof value !== "string") return null;

  let raw = value.trim();
  if (raw === "") return null;

  const alreadyPercent = raw.endsWith("%");
  if (alreadyPercent) raw = raw.slice(0, -1).trim();

  const match = /^([+-]?)(\d+)(?:\.(\d+))?$/.exec(raw);
  if (match === null) return value;

  const sign = match[1] === "-" ? "-" : "";
  const fraction = match[3] ?? "";
  if (alreadyPercent) {
    const decimals = fraction.replace(/0+$/, "");
    return `${sign}${match[2].replace(/^0+(?=\d)/, "") || "0"}${decimals ? `.${decimals}` : ""}`;
  }

  const padded = fraction.padEnd(2, "0");
  const integer = `${match[2]}${padded.slice(0, 2)}`.replace(/^0+(?=\d)/, "");
  const decimals = padded.slice(2).replace(/0+$/, "");
  return `${sign}${integer || "0"}${decimals ? `.${decimals}` : ""}`;
}

const REL_LABELS: Record<Schemas["RelType"], string> = {
  HOLDS: "持股",
  DIRECTOR_OF: "董事",
  SUPERVISOR_OF: "监事",
  EXECUTIVE_OF: "高管",
  LEGAL_REP_OF: "法定代表人",
  CUSTOMER_OF: "客户",
  SUPPLIER_OF: "供应商",
  ACTS_IN_CONCERT: "一致行动",
  VOTING_PROXY: "表决权委托",
  FAMILY_OF: "亲属",
  CONTROLS: "控制",
  SAME_ADDRESS: "同地址",
  SAME_CONTACT: "同联系方式",
  POSSIBLY_SAME_PERSON: "疑似同一人",
  POSSIBLY_SAME_COMPANY: "疑似同一公司",
  SAME_PERSON: "同一人",
  SAME_COMPANY: "同一公司",
};

export function pathStepLabel(step: Schemas["PathStep"]): string {
  const label = REL_LABELS[step.rel_type] ?? step.rel_type;
  if (step.rel_type !== "HOLDS") return label;

  const ratio = formatRatioPercent(step.props?.ratio);
  return ratio === null ? label : `${label} ${ratio}%`;
}

/**
 * Render a graph path as chained text, e.g. "甲 —持股 35%→ 乙 —董事→ 丙".
 * Each step contributes " —<relation>→ <destination>".
 */
export function formatPath(steps: Schemas["PathStep"][]): string {
  if (steps.length === 0) return "";
  let text = steps[0].src_ref.name;
  for (const step of steps) {
    text += ` —${pathStepLabel(step)}→ ${step.dst_ref.name}`;
  }
  return text;
}

export function entityName(ref: Schemas["EntityRef"] | null | undefined): string {
  return ref?.name ?? "";
}

export function entityPair(
  subject: Schemas["EntityRef"] | null | undefined,
  object: Schemas["EntityRef"] | null | undefined,
): string {
  const names = [entityName(subject), entityName(object)].filter((name) => name !== "");
  return names.join(" → ");
}

export const DISMISS_CATEGORIES: { value: Schemas["DismissCategory"]; label: string }[] = [
  { value: "already_disclosed", label: "flags.dismiss_already_disclosed" },
  { value: "different_person", label: "flags.dismiss_different_person" },
  { value: "registry_no_relation", label: "flags.dismiss_registry_no_relation" },
  { value: "extraction_error", label: "flags.dismiss_extraction_error" },
  { value: "other", label: "flags.dismiss_other" },
];

/**
 * Message key for a dismiss category (callers pass it through ``t()``). Unknown values fall back to
 * the raw contract value so a new backend category is still visible.
 */
export function dismissCategoryLabel(value: string | null | undefined): string {
  if (!value) return "";
  const key = DISMISS_CATEGORIES.find((category) => category.value === value)?.label;
  return key ?? value;
}

export function problemCode(error: unknown): string | null {
  if (typeof error !== "object" || error === null) return null;
  const code = (error as { code?: unknown }).code;
  return typeof code === "string" ? code : null;
}

export function formatLayers(layers: Schemas["RuleCoverage"]["layers"]): string {
  const entries = Object.entries(layers ?? {});
  if (entries.length === 0) return "—";
  return entries.map(([provider, count]) => `${provider} ${count}`).join(" / ");
}
