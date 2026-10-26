import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const E1_RUN_ID = "a1111111-1111-4111-8111-111111111111";
export const E2_RUN_ID = "a2222222-2222-4222-8222-222222222222";
export const RUNNING_RUN_ID = "a3333333-3333-4333-8333-333333333333";

export function makeEvalRun(overrides: Partial<Schemas["EvalRun"]> = {}): Schemas["EvalRun"] {
  return {
    id: E1_RUN_ID,
    suite: "E1",
    dataset_version: "2026-10",
    model_version_id: null,
    status: "succeeded",
    metrics: { recall: "0.82", precision: "0.76" },
    started_at: "2026-10-20T08:00:00Z",
    finished_at: "2026-10-20T08:10:00Z",
    ...overrides,
  };
}

export function makeEvalMetric(overrides: Partial<Schemas["EvalMetric"]> = {}): Schemas["EvalMetric"] {
  return {
    key: "SC-1",
    label: "关联关系召回率",
    value: "0.78",
    target: "0.70",
    passed: true,
    ...overrides,
  };
}

export function makeEvalCase(overrides: Partial<Schemas["EvalCase"]> = {}): Schemas["EvalCase"] {
  return {
    case_key: "case-001",
    expected: { relation: "关联方", company: "甲公司" },
    actual: { relation: "关联方", company: "甲公司" },
    passed: true,
    note: null,
    ...overrides,
  };
}

export function makeEvalRunDetail(
  overrides: Partial<Schemas["EvalRunDetail"]> = {},
): Schemas["EvalRunDetail"] {
  return {
    ...makeEvalRun({ id: E2_RUN_ID, suite: "E2", metrics: { f1: "0.87", quote_pass_rate: "0.96" } }),
    cases: [
      makeEvalCase({ case_key: "case-001" }),
      makeEvalCase({
        case_key: "case-002",
        expected: { field: "ratio", value: "35.00" },
        actual: { field: "ratio", value: "30.00" },
        passed: false,
        note: "持股比例抽取错误",
      }),
    ],
    ...overrides,
  };
}

export function makeEvalSummary(overrides: Partial<Schemas["EvalSummary"]> = {}): Schemas["EvalSummary"] {
  return {
    generated_at: "2026-10-25T09:00:00Z",
    sc: [
      makeEvalMetric({ key: "SC-1", label: "关联关系召回率", value: "0.78", target: "0.70", passed: true }),
      makeEvalMetric({
        key: "SC-2",
        label: "引用逐字校验通过率",
        value: "0.96",
        target: "0.95",
        passed: true,
      }),
      makeEvalMetric({ key: "SC-3", label: "字段级 F1", value: "0.86", target: "0.85", passed: true }),
      makeEvalMetric({
        key: "SC-4",
        label: "微调模型单篇抽取成本",
        value: "0.003",
        target: "< DeepSeek 的 1/10",
        passed: false,
      }),
    ],
    suites: [
      {
        suite: "E1",
        latest_run: makeEvalRun({ id: E1_RUN_ID, started_at: "2026-10-20T08:00:00Z" }),
        trend: [
          { started_at: "2026-10-19T08:00:00Z", metrics: { recall: "0.70", precision: "0.72" } },
          { started_at: "2026-10-20T08:00:00Z", metrics: { recall: "0.82", precision: "0.76" } },
        ],
      },
      {
        suite: "E2",
        latest_run: makeEvalRun({
          id: E2_RUN_ID,
          suite: "E2",
          started_at: "2026-10-21T08:00:00Z",
          metrics: { f1: "0.87", quote_pass_rate: "0.96" },
        }),
        trend: [
          { started_at: "2026-10-18T08:00:00Z", metrics: { f1: "0.81" } },
          { started_at: "2026-10-21T08:00:00Z", metrics: { f1: "0.87" } },
        ],
      },
    ],
    ...overrides,
  };
}

export function evalSummaryHandler(summary: Schemas["EvalSummary"] = makeEvalSummary()) {
  return http.get("/api/v1/eval/summary", () => HttpResponse.json(summary));
}

export function evalRunsHandler(items: Schemas["EvalRun"][], total = items.length) {
  return http.get("/api/v1/eval/runs", ({ request }) => {
    const url = new URL(request.url);
    return HttpResponse.json({
      items,
      page: Number(url.searchParams.get("page") ?? "1"),
      size: Number(url.searchParams.get("size") ?? "20"),
      total,
    });
  });
}

/**
 * Serve one page of runs per request, repeating the last page. Lets a test
 * exercise "running → succeeded" polling deterministically.
 */
export function evalRunsSequenceHandler(pages: Schemas["EvalRun"][][]) {
  let call = 0;
  return http.get("/api/v1/eval/runs", () => {
    const index = Math.min(call, pages.length - 1);
    const items = pages[index] ?? [];
    call += 1;
    return HttpResponse.json({ items, page: 1, size: 20, total: items.length });
  });
}

export function evalRunDetailHandler(detail: Schemas["EvalRunDetail"]) {
  return http.get("/api/v1/eval/runs/:run_id", () => HttpResponse.json(detail));
}

export function evalTriggerHandler(
  onTrigger: (body: Schemas["EvalRunCreate"]) => void = () => undefined,
  run?: Schemas["EvalRun"],
) {
  return http.post("/api/v1/eval/runs", async ({ request }) => {
    const body = (await request.json()) as Schemas["EvalRunCreate"];
    onTrigger(body);
    const created =
      run ??
      makeEvalRun({
        id: RUNNING_RUN_ID,
        suite: body.suite,
        dataset_version: body.dataset_version,
        model_version_id: body.model_version_id ?? null,
        status: "running",
        finished_at: null,
        started_at: "2026-10-25T10:00:00Z",
        metrics: {},
      });
    return HttpResponse.json(created, { status: 202 });
  });
}

export function makeEvalProblem(
  code: Schemas["ErrorCode"],
  status: number,
  detail: string,
): Schemas["Problem"] {
  return {
    type: `https://nexus.local/errors/${code.toLowerCase()}`,
    title: code,
    status,
    code,
    detail,
    trace_id: "0123456789abcdef0123456789abcdef",
  };
}
