import type { Schemas } from "@/api/client";

const CONTROL_TYPE_META: Record<Schemas["UboControlType"], { label: string; color: string; rank: number }> = {
  equity_25: { label: "间接持股 ≥25%", color: "blue", rank: 0 },
  voting_proxy: { label: "表决权委托", color: "purple", rank: 1 },
  concert_action: { label: "一致行动", color: "geekblue", rank: 2 },
  agreement_control: { label: "协议控制", color: "cyan", rank: 3 },
  senior_management_fallback: { label: "高管兜底（无法识别）", color: "default", rank: 4 },
};

export function controlTypeLabel(value: Schemas["UboControlType"]): string {
  return CONTROL_TYPE_META[value]?.label ?? value;
}

export function controlTypeColor(value: Schemas["UboControlType"]): string {
  return CONTROL_TYPE_META[value]?.color ?? "default";
}

/** Tie-breaker when two owners have the same aggregate ratio. */
export function controlTypeRank(value: Schemas["UboControlType"]): number {
  return CONTROL_TYPE_META[value]?.rank ?? 99;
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

/** Render a penetration path as chained text, e.g. "张三 —持股 60%→ A 公司 —持股 50%→ 目标公司". */
export function formatUboPath(steps: Schemas["PathStep"][]): string {
  if (steps.length === 0) return "";
  let text = steps[0].src_ref.name;
  for (const step of steps) {
    text += ` —${pathStepLabel(step)}→ ${step.dst_ref.name}`;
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
