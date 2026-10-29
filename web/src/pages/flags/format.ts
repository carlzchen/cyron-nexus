import type { Schemas } from "@/api/client";
import { translate } from "@/i18n";

const SEVERITY_ORDER: Record<Schemas["Severity"], number> = {
  high: 0,
  medium: 1,
  low: 2,
  info: 3,
};

const SEVERITY_COLOR: Record<Schemas["Severity"], string> = {
  high: "red",
  medium: "orange",
  low: "gold",
  info: "default",
};

export function severityRank(severity: Schemas["Severity"]): number {
  return SEVERITY_ORDER[severity] ?? 99;
}

export function severityColor(severity: Schemas["Severity"]): string {
  return SEVERITY_COLOR[severity] ?? "default";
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

// Relation labels are shared with the graph page, so both surfaces use the same wording.
const REL_KEYS: Record<Schemas["RelType"], string> = {
  HOLDS: "graph.rel.HOLDS",
  DIRECTOR_OF: "graph.rel.DIRECTOR_OF",
  SUPERVISOR_OF: "graph.rel.SUPERVISOR_OF",
  EXECUTIVE_OF: "graph.rel.EXECUTIVE_OF",
  LEGAL_REP_OF: "graph.rel.LEGAL_REP_OF",
  CUSTOMER_OF: "graph.rel.CUSTOMER_OF",
  SUPPLIER_OF: "graph.rel.SUPPLIER_OF",
  ACTS_IN_CONCERT: "graph.rel.ACTS_IN_CONCERT",
  VOTING_PROXY: "graph.rel.VOTING_PROXY",
  FAMILY_OF: "graph.rel.FAMILY_OF",
  CONTROLS: "graph.rel.CONTROLS",
  SAME_ADDRESS: "graph.rel.SAME_ADDRESS",
  SAME_CONTACT: "graph.rel.SAME_CONTACT",
  POSSIBLY_SAME_PERSON: "graph.rel.POSSIBLY_SAME_PERSON",
  POSSIBLY_SAME_COMPANY: "graph.rel.POSSIBLY_SAME_COMPANY",
  SAME_PERSON: "graph.rel.SAME_PERSON",
  SAME_COMPANY: "graph.rel.SAME_COMPANY",
};

type Translator = (key: string) => string;

const defaultTranslator: Translator = (key) => translate("zh-CN", key);

export function pathStepLabel(step: Schemas["PathStep"], t: Translator = defaultTranslator): string {
  const label = t(REL_KEYS[step.rel_type] ?? step.rel_type);
  if (step.rel_type !== "HOLDS") return label;

  const ratio = formatRatioPercent(step.props?.ratio);
  return ratio === null ? label : `${label} ${ratio}%`;
}

/**
 * Render a graph path as chained text, e.g. "甲 —持股 35%→ 乙 —董事→ 丙".
 * Each step contributes " —<relation>→ <destination>".
 */
export function formatPath(steps: Schemas["PathStep"][], t: Translator = defaultTranslator): string {
  if (steps.length === 0) return "";
  let text = steps[0].src_ref.name;
  for (const step of steps) {
    text += ` —${pathStepLabel(step, t)}→ ${step.dst_ref.name}`;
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
