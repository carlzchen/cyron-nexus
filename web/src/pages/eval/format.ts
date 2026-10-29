import dayjs from "dayjs";
import type { Schemas } from "@/api/client";

/** Suite order and labels from planning/spec.md §21. */
export const EVAL_SUITES: Schemas["EvalSuite"][] = [
  "E1",
  "E2",
  "E3",
  "E4",
  "E5",
  "E6",
  "E7",
  "E8",
  "E9",
  "E10",
];

/** Message keys (not copy): render through `t()` so every display language works. */
export const SUITE_LABELS: Record<Schemas["EvalSuite"], string> = {
  E1: "eval.suite_e1",
  E2: "eval.suite_e2",
  E3: "eval.suite_e3",
  E4: "eval.suite_e4",
  E5: "eval.suite_e5",
  E6: "eval.suite_e6",
  E7: "eval.suite_e7",
  E8: "eval.suite_e8",
  E9: "eval.suite_e9",
  E10: "eval.suite_e10",
};

/**
 * Primary metric plotted on a suite's trend line. The backend owns the metric
 * names; unknown / missing keys fall back to the first numeric metric so a new
 * suite still renders a line.
 */
const SUITE_PRIMARY_METRIC: Record<Schemas["EvalSuite"], string> = {
  E1: "recall",
  E2: "f1",
  E3: "precision",
  E4: "f1",
  E5: "accuracy",
  E6: "accuracy",
  E7: "completion_rate",
  E8: "pass_rate",
  E9: "recall",
  E10: "char_accuracy",
};

/** Contract says metric values are decimal strings; null means "no data". */
export function formatMetricValue(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed === "" ? "—" : trimmed;
  }
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : "—";
  if (typeof value === "boolean") return value ? "true" : "false";
  try {
    const encoded = JSON.stringify(value);
    return encoded === undefined ? String(value) : encoded;
  } catch {
    return String(value);
  }
}

/** Parse a metric value without losing nulls (the UI must show "—", not 0). */
export function numericValue(value: unknown): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (trimmed === "") return null;
    const parsed = Number(trimmed);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

export type TrendSeriesPoint = { started_at: string; value: number };

export type TrendSeries = { metric_key: string | null; points: TrendSeriesPoint[] };

/**
 * Pick the metric plotted for a suite and keep at most `limit` most recent
 * points (contract: backend already caps at 20; enforce it defensively).
 */
export function trendSeries(
  entry: Schemas["EvalSummary"]["suites"][number],
  limit = 20,
): TrendSeries {
  const trend = entry.trend.slice(-limit);
  if (trend.length === 0) return { metric_key: null, points: [] };

  const preferred = SUITE_PRIMARY_METRIC[entry.suite];
  let metricKey: string | null = null;
  if (trend.some((point) => numericValue(point.metrics?.[preferred]) !== null)) {
    metricKey = preferred;
  } else {
    for (const point of trend) {
      for (const [key, raw] of Object.entries(point.metrics ?? {})) {
        if (numericValue(raw) !== null) {
          metricKey = key;
          break;
        }
      }
      if (metricKey !== null) break;
    }
  }
  if (metricKey === null) return { metric_key: null, points: [] };

  const key = metricKey;
  const points = trend.flatMap((point): TrendSeriesPoint[] => {
    const value = numericValue(point.metrics?.[key]);
    return value === null ? [] : [{ started_at: point.started_at, value }];
  });
  return { metric_key: key, points };
}

/** Label is a message key: callers pass it through `t()`. */
export function metricStatus(passed: boolean | undefined): { label: string; color: string } {
  if (passed === true) return { label: "eval.status_pass", color: "green" };
  if (passed === false) return { label: "eval.status_fail", color: "red" };
  return { label: "eval.status_unknown", color: "default" };
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = dayjs(value);
  return parsed.isValid() ? parsed.format("YYYY-MM-DD HH:mm") : value;
}

export function formatCaseValue(value: unknown): string {
  return formatMetricValue(value);
}
