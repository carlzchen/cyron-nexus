import type { Schemas } from "@/api/client";

/** Contract range for `OrgSettings.private_retention_days`. */
export const RETENTION_MIN_DAYS = 1;
export const RETENTION_MAX_DAYS = 3650;

export type ThresholdOverrides = Schemas["OrgSettings"]["rule_threshold_overrides"];

export type ThresholdParseResult =
  | { ok: true; value: ThresholdOverrides }
  | { ok: false; message: string };

export type RetentionParseResult =
  | { ok: true; value: number }
  | { ok: false; message: string };

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * V8 reports `JSON.parse` failures as "… in JSON at position N (line L column C)".
 * Older engines only include the offset, so derive the line/column ourselves.
 */
function positionToLineColumn(text: string, position: number): string {
  const before = text.slice(0, Math.min(Math.max(position, 0), text.length));
  const lines = before.split("\n");
  const column = (lines[lines.length - 1] ?? "").length + 1;
  return `第 ${lines.length} 行第 ${column} 列`;
}

/**
 * V8 sometimes omits the offset for "Unexpected token" errors and only embeds
 * the last few characters of the input:
 *   Unexpected token '}', ..."n_ratio": }}" is not valid JSON
 * Recover the offset by locating that excerpt (a suffix of the input) and the
 * offending token inside it.
 */
function unexpectedTokenPosition(text: string, message: string): number | null {
  const match = /^Unexpected token '(.+?)', (\.\.\.)?"([\s\S]*)" is not valid JSON$/.exec(message);
  if (match === null) return null;

  const token = match[1];
  const truncated = match[2] !== undefined;
  const excerpt = match[3];
  const base = truncated ? text.lastIndexOf(excerpt) : 0;
  if (base < 0) return null;

  const tokenOffset = excerpt.indexOf(token);
  if (tokenOffset < 0) return null;

  const position = base + tokenOffset;
  return position <= text.length ? position : null;
}

export function jsonErrorLocation(text: string, error: unknown): string | null {
  if (!(error instanceof SyntaxError)) return null;

  const message = error.message;
  const lineColumn = /line\s+(\d+)\s+column\s+(\d+)/i.exec(message);
  if (lineColumn !== null) return `第 ${lineColumn[1]} 行第 ${lineColumn[2]} 列`;

  const positionMatch = /position\s+(\d+)/i.exec(message);
  if (positionMatch !== null) {
    const position = Number(positionMatch[1]);
    if (Number.isFinite(position) && position >= 0) {
      return positionToLineColumn(text, position);
    }
  }

  const recovered = unexpectedTokenPosition(text, message);
  return recovered === null ? null : positionToLineColumn(text, recovered);
}

/**
 * Parse and structurally validate the rule-threshold override editor.
 *
 * The contract types overrides as `{ [rule_id]: { [param]: string } }`; no
 * numeric values are allowed even when the threshold is a number, so invalid
 * shapes are rejected before the PATCH is sent.
 */
export function parseThresholdOverrides(text: string): ThresholdParseResult {
  const trimmed = text.trim();
  if (trimmed === "") return { ok: true, value: {} };

  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch (error) {
    const location = jsonErrorLocation(trimmed, error);
    const detail = error instanceof Error ? error.message : String(error);
    return {
      ok: false,
      message: location === null ? `JSON 格式错误：${detail}` : `JSON 格式错误（${location}）：${detail}`,
    };
  }

  if (!isPlainObject(parsed)) {
    return {
      ok: false,
      message: '阈值覆盖必须是 JSON 对象，例如 {"CN-01": {"min_ratio": "0.05"}}',
    };
  }

  const value: ThresholdOverrides = {};
  for (const [ruleId, params] of Object.entries(parsed)) {
    if (!isPlainObject(params)) {
      return { ok: false, message: `${ruleId} 必须是一个对象，例如 {"min_ratio": "0.05"}` };
    }

    const ruleParams: Record<string, string> = {};
    for (const [key, rawValue] of Object.entries(params)) {
      if (typeof rawValue !== "string") {
        return {
          ok: false,
          message: `${ruleId}.${key} 的值必须是字符串（合约要求阈值以字符串表示）`,
        };
      }
      ruleParams[key] = rawValue;
    }
    value[ruleId] = ruleParams;
  }

  return { ok: true, value };
}

/** Validate the 1–3650 day retention window before the form is submitted. */
export function validateRetentionDays(raw: string): RetentionParseResult {
  const trimmed = raw.trim();
  if (trimmed === "") return { ok: false, message: "请填写私有资料保留期" };
  if (!/^\d+$/.test(trimmed)) return { ok: false, message: "保留期必须是整数天数" };

  const value = Number(trimmed);
  if (!Number.isSafeInteger(value)) return { ok: false, message: "保留期必须是整数天数" };
  if (value < RETENTION_MIN_DAYS || value > RETENTION_MAX_DAYS) {
    return {
      ok: false,
      message: `保留期必须在 ${RETENTION_MIN_DAYS}–${RETENTION_MAX_DAYS} 天之间`,
    };
  }

  return { ok: true, value };
}

/** `datetime-local` value → contract date-time (undefined when empty/invalid). */
export function toIsoDateTime(value: string): string | undefined {
  if (value.trim() === "") return undefined;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

export function problemCode(error: unknown): string | null {
  if (typeof error !== "object" || error === null) return null;
  const code = (error as { code?: unknown }).code;
  return typeof code === "string" ? code : null;
}
