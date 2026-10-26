/** KYB / UBO helpers: USCC validation, control-type copy and owner ordering. */
import type { Schemas } from "@/api/client";

/**
 * Contract pattern for `KybProjectCreate.uscc`
 * (contracts/openapi.yaml `KybProjectCreate`). Lowercase input is normalised
 * before it is validated, so the UI can accept either case.
 */
export const USCC_PATTERN = /^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$/;

/** Chinese copy for `UboControlType` (AC1: the table must not show enum values). */
export const CONTROL_TYPE_LABELS: Record<Schemas["UboControlType"], string> = {
  equity_25: "间接持股 ≥25%",
  voting_proxy: "表决权委托",
  concert_action: "一致行动",
  agreement_control: "协议控制",
  senior_management_fallback: "兜底高管（无法识别）",
};

const REL_TYPE_LABELS: Partial<Record<Schemas["RelType"], string>> = {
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

export function controlTypeLabel(type: Schemas["UboControlType"]): string {
  return CONTROL_TYPE_LABELS[type] ?? type;
}

export function relTypeLabel(type: Schemas["RelType"]): string {
  return REL_TYPE_LABELS[type] ?? type;
}

/** `ratio` is a decimal string in 0–1. Invalid input is treated as unknown (0). */
export function ratioValue(ratio: string): number {
  const value = Number(ratio);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

/** Render a contract ratio (`"0.2567"`) as a trimmed percentage (`"25.67%"`). */
export function formatRatio(ratio: string): string {
  const percent = ratioValue(ratio) * 100;
  return `${percent.toFixed(2).replace(/\.?0+$/, "")}%`;
}

export interface OwnerSplit {
  /** Owners with a positive ratio, highest first (AC1). */
  listed: Schemas["UboResult"][];
  /**
   * Owners whose ratio could not be identified (0%). They stay out of the UBO
   * list but are counted in the "未识别" statistic.
   */
  unrecognized: Schemas["UboResult"][];
}

export function splitOwners(owners: Schemas["UboResult"][]): OwnerSplit {
  const listed: Schemas["UboResult"][] = [];
  const unrecognized: Schemas["UboResult"][] = [];

  for (const owner of owners) {
    if (ratioValue(owner.ratio) > 0) listed.push(owner);
    else unrecognized.push(owner);
  }

  listed.sort((left, right) => ratioValue(right.ratio) - ratioValue(left.ratio));
  return { listed, unrecognized };
}

/**
 * Missing ownership layers are carried per owner in `missing_note`; the
 * contract's `UboResultPage` has no organisation-level missing-layer field.
 */
export function missingLayers(owners: Schemas["UboResult"][]): string[] {
  const notes = owners
    .filter((owner) => owner.incomplete)
    .map((owner) => owner.missing_note?.trim())
    .filter((note): note is string => typeof note === "string" && note.length > 0);
  return Array.from(new Set(notes));
}
