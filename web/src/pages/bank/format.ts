import type { Schemas } from "@/api/client";
import type { MessageKey } from "@/i18n/messages";

type BankColumnMapping = Schemas["BankColumnMapping"];
type BankImportStatus = Schemas["BankImportStatus"];

/** Translator shape accepted by the helpers below (matches `useI18n().t`). */
export type Translate = (key: MessageKey, vars?: Record<string, string | number>) => string;

/** Status labels are message keys; the tag is translated at render time. */
export const IMPORT_STATUS_META: Record<BankImportStatus, { labelKey: MessageKey; color: string }> = {
  proposed: { labelKey: "bank.status_proposed", color: "gold" },
  confirmed: { labelKey: "bank.status_confirmed", color: "blue" },
  imported: { labelKey: "bank.status_imported", color: "success" },
  failed: { labelKey: "bank.status_failed", color: "error" },
};

export const DIRECTION_LABELS: Record<Schemas["BankTransaction"]["direction"], MessageKey> = {
  in: "bank.direction_in",
  out: "bank.direction_out",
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
  labelKey: MessageKey;
  /** Required on its own; direction_expr is required unless debit+credit are both set. */
  required: boolean;
};

export const MAPPING_FIELDS: MappingField[] = [
  { key: "txn_at", labelKey: "bank.field_txn_at", required: true },
  { key: "amount", labelKey: "bank.field_amount", required: true },
  { key: "direction_expr", labelKey: "bank.field_direction_expr", required: false },
  { key: "counterparty_name", labelKey: "bank.field_counterparty_name", required: true },
  { key: "balance", labelKey: "bank.field_balance", required: false },
  { key: "summary", labelKey: "bank.field_summary", required: false },
  { key: "counterparty_account", labelKey: "bank.field_counterparty_account", required: false },
  { key: "currency", labelKey: "bank.field_currency", required: false },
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
export function formatAccount(last4: string | null | undefined, t: Translate): string {
  const compact = (last4 ?? "").replace(/\s+/g, "");
  if (compact === "") return "—";
  return t("bank.account_last4", { last4: compact.slice(-4) });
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
): MessageKey[] {
  const missing: MessageKey[] = [];
  if (!hasValue(columns.txn_at)) missing.push("bank.missing_txn_at");
  if (!hasValue(columns.amount)) missing.push("bank.missing_amount");
  const directionMapped =
    hasValue(columns.direction_expr) || (hasValue(debitCredit.debit) && hasValue(debitCredit.credit));
  if (!directionMapped) missing.push("bank.missing_direction");
  if (!hasValue(columns.counterparty_name)) missing.push("bank.missing_counterparty_name");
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

export function counterpartyLabel(txn: Schemas["BankTransaction"], t: Translate): string {
  const parts: string[] = [];
  if (txn.counterparty_name) parts.push(txn.counterparty_name);
  else if (txn.counterparty_entity) parts.push(txn.counterparty_entity.name);
  if (txn.counterparty_last4) parts.push(formatAccount(txn.counterparty_last4, t));
  return parts.length > 0 ? parts.join(" · ") : "—";
}

export function problemCode(error: unknown): string | null {
  if (typeof error !== "object" || error === null) return null;
  const code = (error as { code?: unknown }).code;
  return typeof code === "string" ? code : null;
}
