import type { Schemas } from "@/api/client";
import type { MessageKey } from "@/i18n/messages";

/** Callers pass their `t()` so every label follows the selected display language. */
type Translator = (key: MessageKey | string, vars?: Record<string, string | number>) => string;

const CONTROL_TYPE_META: Record<
  Schemas["UboControlType"],
  { label: MessageKey; color: string; rank: number }
> = {
  equity_25: { label: "kyb.control.equity_25", color: "blue", rank: 0 },
  voting_proxy: { label: "kyb.control.voting_proxy", color: "purple", rank: 1 },
  concert_action: { label: "kyb.control.concert_action", color: "geekblue", rank: 2 },
  agreement_control: { label: "kyb.control.agreement_control", color: "cyan", rank: 3 },
  senior_management_fallback: {
    label: "kyb.control.senior_management_fallback",
    color: "default",
    rank: 4,
  },
};

export function controlTypeLabel(value: Schemas["UboControlType"], t: Translator): string {
  const meta = CONTROL_TYPE_META[value];
  return meta === undefined ? value : t(meta.label);
}

export function controlTypeColor(value: Schemas["UboControlType"]): string {
  return CONTROL_TYPE_META[value]?.color ?? "default";
}

/** Tie-breaker when two owners have the same aggregate ratio. */
export function controlTypeRank(value: Schemas["UboControlType"]): number {
  return CONTROL_TYPE_META[value]?.rank ?? 99;
}

const PROVIDER_KEYS: Record<Schemas["PathStep"]["provider"], MessageKey> = {
  document: "kyb.provider.document",
  qcc_mcp: "kyb.provider.qcc_mcp",
  tianyancha_mcp: "kyb.provider.tianyancha_mcp",
  akshare: "kyb.provider.akshare",
  gleif: "kyb.provider.gleif",
  fixture: "kyb.provider.fixture",
  review: "kyb.provider.review",
};

/** Display name for a data provider; unknown providers fall back to the contract value. */
export function providerLabel(value: Schemas["PathStep"]["provider"], t: Translator): string {
  const key = PROVIDER_KEYS[value];
  return key === undefined ? value : t(key);
}

const USCC_PATTERN = /^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$/;

/** Trim separators and normalise to the upper-case alphabet the contract allows. */
export function normalizeUscc(value: string): string {
  return value.replace(/\s+/g, "").toUpperCase();
}

/** Format check mirrors the KybProjectCreate.uscc pattern in contracts/openapi.yaml. */
export function isUsccFormatValid(value: string): boolean {
  return USCC_PATTERN.test(normalizeUscc(value));
}

type DecimalParts = { negative: boolean; integer: string; fraction: string };

function splitDecimal(value: string): DecimalParts | null {
  const match = /^([+-]?)(\d+)(?:\.(\d+))?$/.exec(value.trim());
  if (match === null) return null;
  return {
    negative: match[1] === "-",
    integer: match[2].replace(/^0+(?=\d)/, ""),
    fraction: match[3] ?? "",
  };
}

/** Compare two non-negative decimal strings by magnitude without floating point. */
function compareMagnitude(left: DecimalParts, right: DecimalParts): number {
  if (left.integer.length !== right.integer.length) {
    return left.integer.length < right.integer.length ? -1 : 1;
  }
  if (left.integer !== right.integer) return left.integer < right.integer ? -1 : 1;

  const width = Math.max(left.fraction.length, right.fraction.length);
  const leftFraction = left.fraction.padEnd(width, "0");
  const rightFraction = right.fraction.padEnd(width, "0");
  if (leftFraction === rightFraction) return 0;
  return leftFraction < rightFraction ? -1 : 1;
}

/**
 * Descending comparator for the contract's decimal ratio strings (0–1).
 * Invalid values sort last so the page still renders instead of crashing.
 */
export function compareRatioDesc(left: string, right: string): number {
  const a = splitDecimal(left);
  const b = splitDecimal(right);
  if (a === null && b === null) return 0;
  if (a === null) return 1;
  if (b === null) return -1;

  if (a.negative !== b.negative) return a.negative ? 1 : -1;
  if (a.negative && b.negative) {
    // -x: the larger magnitude comes first when sorting descending.
    return compareMagnitude(b, a);
  }
  return -compareMagnitude(a, b);
}

/** True for "0", "0.00", "+0.000" — those owners cannot be identified. */
export function isZeroRatio(value: string): boolean {
  const parsed = splitDecimal(value);
  if (parsed === null) return false;
  return parsed.integer === "0" && /^0*$/.test(parsed.fraction);
}

/**
 * Turn a 0–1 decimal string (contract: ratios are decimal strings) into a
 * percentage without floating point rounding surprises.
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

const REL_KEYS: Record<Schemas["RelType"], MessageKey> = {
  HOLDS: "kyb.rel.HOLDS",
  DIRECTOR_OF: "kyb.rel.DIRECTOR_OF",
  SUPERVISOR_OF: "kyb.rel.SUPERVISOR_OF",
  EXECUTIVE_OF: "kyb.rel.EXECUTIVE_OF",
  LEGAL_REP_OF: "kyb.rel.LEGAL_REP_OF",
  CUSTOMER_OF: "kyb.rel.CUSTOMER_OF",
  SUPPLIER_OF: "kyb.rel.SUPPLIER_OF",
  ACTS_IN_CONCERT: "kyb.rel.ACTS_IN_CONCERT",
  VOTING_PROXY: "kyb.rel.VOTING_PROXY",
  FAMILY_OF: "kyb.rel.FAMILY_OF",
  CONTROLS: "kyb.rel.CONTROLS",
  SAME_ADDRESS: "kyb.rel.SAME_ADDRESS",
  SAME_CONTACT: "kyb.rel.SAME_CONTACT",
  POSSIBLY_SAME_PERSON: "kyb.rel.POSSIBLY_SAME_PERSON",
  POSSIBLY_SAME_COMPANY: "kyb.rel.POSSIBLY_SAME_COMPANY",
  SAME_PERSON: "kyb.rel.SAME_PERSON",
  SAME_COMPANY: "kyb.rel.SAME_COMPANY",
};

export function pathStepLabel(step: Schemas["PathStep"], t: Translator): string {
  const key = REL_KEYS[step.rel_type];
  const label = key === undefined ? step.rel_type : t(key);
  if (step.rel_type !== "HOLDS") return label;

  const ratio = formatRatioPercent(step.props?.ratio);
  return ratio === null ? label : `${label} ${ratio}%`;
}

/** Render a penetration path as chained text, e.g. "张三 —持股 60%→ A 公司 —持股 50%→ 目标公司". */
export function formatUboPath(steps: Schemas["PathStep"][], t: Translator): string {
  if (steps.length === 0) return "";
  let text = steps[0].src_ref.name;
  for (const step of steps) {
    text += ` —${pathStepLabel(step, t)}→ ${step.dst_ref.name}`;
  }
  return text;
}

/** Distinct missing-layer notes reported on the owners of an incomplete computation. */
export function missingLayers(items: Schemas["UboResult"][]): string[] {
  const notes: string[] = [];
  const seen = new Set<string>();
  for (const item of items) {
    const note = item.missing_note?.trim();
    if (!note || seen.has(note)) continue;
    seen.add(note);
    notes.push(note);
  }
  return notes;
}
