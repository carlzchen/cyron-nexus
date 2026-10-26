import type { Schemas } from "@/api/client";

type BankColumnMapping = Schemas["BankColumnMapping"];
type BankImportStatus = Schemas["BankImportStatus"];

export const IMPORT_STATUS_META: Record<BankImportStatus, { label: string; color: string }> = {
  proposed: { label: "待确认", color: "gold" },
  confirmed: { label: "已确认", color: "blue" },
  imported: { label: "已导入", color: "success" },
  failed: { label: "导入失败", color: "error" },
};

export const DIRECTION_LABELS: Record<Schemas["BankTransaction"]["direction"], string> = {
  in: "收入",
  out: "支出",
};

/** Unified fields shown in the column-mapping confirmation form. */
export type MappingFieldKey =
  | "txn_at"
  | "amount"
  | "direction_expr"
  | "counterparty_name"
  | "balance"
  | "summary"
  | "counterparty_account"
  | "currency";

export type MappingField = {
  key: MappingFieldKey;
  label: string;
  /** Required on its own; direction_expr is required unless debit+credit are both set. */
  required: boolean;
};

export const MAPPING_FIELDS: MappingField[] = [
  { key: "txn_at", label: "交易日期时间", required: true },
  { key: "amount", label: "金额", required: true },
  { key: "direction_expr", label: "方向（表达式，或填写下方借方/贷方两列）", required: false },
  { key: "counterparty_name", label: "对手方名称", required: true },
  { key: "balance", label: "余额", required: false },
  { key: "summary", label: "摘要", required: false },
  { key: "counterparty_account", label: "对手方账号", required: false },
  { key: "currency", label: "币种", required: false },
];

const DECIMAL_RE = /^([+-]?)(\d+)(?:\.(\d*))?$/;

/** Increase a non-negative integer written as decimal digits, no numeric parsing. */
function incrementDigits(digits: string): string {
  const chars = digits.split("");
  let index = chars.length - 1;
  while (index >= 0) {
    if (chars[index] === "9") {
      chars[index] = "0";
      index -= 1;
    } else {
      chars[index] = String.fromCharCode(chars[index].charCodeAt(0) + 1);
      break;
    }
  }
  if (index < 0) chars.unshift("1");
  return chars.join("");
}

/**
 * Format a contract decimal string with thousands separators and exactly two
 * decimals. The value is only manipulated as text: no float/Number conversion,
 * so 0.1 + 0.2 style artefacts can never appear. Values that are not decimal
 * strings (e.g. a corrupted backend payload) are returned unchanged.
 */
export function formatAmount(value: string): string {
  const match = DECIMAL_RE.exec(value.trim());
  if (match === null) return value;

  const sign = match[1] === "-" ? "-" : "";
  const integerPart = match[2];
  const fraction = match[3] ?? "";
  const firstTwo = fraction.slice(0, 2).padEnd(2, "0");
  const roundUp = (fraction[2] ?? "") >= "5";

  let digits = `${integerPart}${firstTwo}`.replace(/^0+(?=\d)/, "");
  if (roundUp) digits = incrementDigits(digits);
  digits = digits.padStart(3, "0");

  const integer = digits.slice(0, -2).replace(/^0+(?=\d)/, "");
  const decimals = digits.slice(-2);
  const grouped = integer.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const isZero = integer === "0" && decimals === "00";

  return `${isZero ? "" : sign}${grouped}.${decimals}`;
}

/**
 * Only ever render the last four characters of an account. Even if the API
 * mistakenly returns a full card number in `account_last4`, the extra digits
 * never reach the DOM (US-24 AC1 / T44 AC4).
 */
export function formatAccount(last4: string | null | undefined): string {
  const compact = (last4 ?? "").replace(/\s+/g, "");
  if (compact === "") return "—";
  return `尾号 ${compact.slice(-4)}`;
}

/** Extract the four-digit echo of an account number typed into the form. */
export function lastFour(accountNo: string): string {
  const compact = accountNo.replace(/\s+/g, "");
  return compact.length >= 4 ? compact.slice(-4) : "";
}

/**
 * The backend normalises mixed date formats, so the UI must not re-parse or
 * guess: show exactly the RFC 3339 value it returned.
 */
export function formatTxnAt(value: string): string {
  return value.trim();
}

function hasValue(value: string | undefined): boolean {
  return (value ?? "").trim() !== "";
}

/**
 * Required mapping per contracts/openapi.yaml#BankColumnMapping: txn_at,
 * amount, direction_expr (or both debit and credit), counterparty_name.
 */
export function missingRequiredMapping(
  columns: Record<string, string>,
  debitCredit: { debit: string; credit: string },
): string[] {
  const missing: string[] = [];
  if (!hasValue(columns.txn_at)) missing.push("交易日期时间（txn_at）");
  if (!hasValue(columns.amount)) missing.push("金额（amount）");
  const directionMapped =
    hasValue(columns.direction_expr) || (hasValue(debitCredit.debit) && hasValue(debitCredit.credit));
  if (!directionMapped) missing.push("方向（direction_expr，或借方/贷方两列）");
  if (!hasValue(columns.counterparty_name)) missing.push("对手方名称（counterparty_name）");
  return missing;
}

/** Build the `proposed_mapping` request body, keeping the LLM's other settings. */
export function buildMapping(
  base: BankColumnMapping | null | undefined,
  columns: Record<string, string>,
  debitCredit: { debit: string; credit: string },
): BankColumnMapping {
  const cleaned: Record<string, string> = {};
  for (const [key, value] of Object.entries(columns)) {
    const trimmed = value.trim();
    if (trimmed !== "") cleaned[key] = trimmed;
  }

  const mapping: BankColumnMapping = {
    header_row: base?.header_row ?? 1,
    columns: cleaned,
    amount_sign: base?.amount_sign ?? "as_is",
  };
  if (base?.date_formats !== undefined) mapping.date_formats = base.date_formats;

  const debit = debitCredit.debit.trim();
  const credit = debitCredit.credit.trim();
  if (debit !== "" || credit !== "") {
    mapping.debit_credit = {
      ...(debit !== "" ? { debit } : {}),
      ...(credit !== "" ? { credit } : {}),
    };
  }
  return mapping;
}

export function counterpartyLabel(txn: Schemas["BankTransaction"]): string {
  const parts: string[] = [];
  if (txn.counterparty_name) parts.push(txn.counterparty_name);
  else if (txn.counterparty_entity) parts.push(txn.counterparty_entity.name);
  if (txn.counterparty_last4) parts.push(formatAccount(txn.counterparty_last4));
  return parts.length > 0 ? parts.join(" · ") : "—";
}

export function problemCode(error: unknown): string | null {
  if (typeof error !== "object" || error === null) return null;
  const code = (error as { code?: unknown }).code;
  return typeof code === "string" ? code : null;
}
