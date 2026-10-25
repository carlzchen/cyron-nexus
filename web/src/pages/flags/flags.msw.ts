import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const FLAG_PROJECT_ID = "a1111111-1111-4111-8111-111111111111";

export function makeFlag(overrides: Partial<Schemas["Flag"]> = {}): Schemas["Flag"] {
  return {
    id: "f1111111-1111-4111-8111-111111111111",
    rule_id: "CN-01",
    rule_version: "1.0.0",
    title: "客户与发行人一方存在强关系路径",
    severity: "high",
    outcome: "hit",
    subject: {
      id: "e1111111-1111-4111-8111-111111111111",
      kind: "company",
      name: "甲",
    },
    object: {
      id: "e2222222-2222-4222-8222-222222222222",
      kind: "company",
      name: "乙",
    },
    review_status: "open",
    sac_refs: ["5-12-14"],
    degraded_level: 0,
    still_hit: true,
    missing_requirements: [],
    paths_count: 1,
    created_at: "2026-10-25T08:00:00Z",
    updated_at: "2026-10-25T08:00:00Z",
    ...overrides,
  };
}

export function makeFlagDetail(overrides: Partial<Schemas["FlagDetail"]> = {}): Schemas["FlagDetail"] {
  return {
    ...makeFlag(),
    explanation: "甲通过持股和任职关系与乙、丙相连。",
    path: [],
    alt_paths: [],
    evidence: [],
    reviews: [],
    ...overrides,
  };
}

export function makeReview(
  overrides: Partial<Schemas["Review"]> = {},
  body?: Schemas["FlagReviewCreate"],
): Schemas["Review"] {
  return {
    id: "d1111111-1111-4111-8111-111111111111",
    target_type: "flag",
    target_id: "f1111111-1111-4111-8111-111111111111",
    decision: body?.decision ?? "confirm",
    dismiss_category: body?.dismiss_category ?? null,
    reason: body?.reason ?? "复核通过",
    reviewer: {
      user_id: "c1111111-1111-4111-8111-111111111111",
      display_name: "复核人",
    },
    created_at: "2026-10-25T09:00:00Z",
    ...overrides,
  };
}

export function makeRuleRun(overrides: Partial<Schemas["RuleRunSummary"]> = {}): Schemas["RuleRunSummary"] {
  return {
    rule_run_id: "b1111111-1111-4111-8111-111111111111",
    rule_set_code: "cn_ipo",
    rule_set_version: "1.0.0",
    status: "succeeded",
    backend: "neo4j",
    degraded_level: 0,
    started_at: "2026-10-25T07:00:00Z",
    finished_at: "2026-10-25T07:05:00Z",
    coverage: [
      {
        rule_id: "CN-01",
        title: "客户供应商强关系",
        targets: 5,
        targets_with_data: 3,
        hits: 1,
        data_insufficient: 0,
        layers: { document: 4, fixture: 1 },
      },
      {
        rule_id: "CN-04",
        title: "客户同时为供应商",
        targets: 2,
        targets_with_data: 0,
        hits: 0,
        data_insufficient: 1,
        layers: {},
      },
    ],
    ...overrides,
  };
}

export function flagListHandler(items: Schemas["Flag"][], total = items.length) {
  return http.get("/api/v1/projects/:project_id/flags", ({ request }) => {
    const url = new URL(request.url);
    const outcome = url.searchParams.get("outcome");
    const filtered = outcome === null ? items : items.filter((item) => item.outcome === outcome);
    return HttpResponse.json({
      items: filtered,
      page: Number(url.searchParams.get("page") ?? "1"),
      size: Number(url.searchParams.get("size") ?? "20"),
      total: outcome === null ? total : filtered.length,
    });
  });
}

export function flagDetailHandler(detail: Schemas["FlagDetail"]) {
  return http.get("/api/v1/projects/:project_id/flags/:flag_id", () => HttpResponse.json(detail));
}

export function ruleRunHandler(summary: Schemas["RuleRunSummary"]) {
  return http.get("/api/v1/projects/:project_id/rule-runs/latest", () => HttpResponse.json(summary));
}

export function flagReviewHandler(onReview: (body: Schemas["FlagReviewCreate"]) => void = () => undefined) {
  return http.post("/api/v1/projects/:project_id/flags/:flag_id/reviews", async ({ request }) => {
    const body = (await request.json()) as Schemas["FlagReviewCreate"];
    onReview(body);
    return HttpResponse.json(makeReview({}, body), { status: 201 });
  });
}

export function makeProblem(code: Schemas["ErrorCode"], status: number, detail: string): Schemas["Problem"] {
  return {
    type: `https://nexus.local/errors/${code.toLowerCase()}`,
    title: code,
    status,
    code,
    detail,
    trace_id: "0123456789abcdef0123456789abcdef",
  };
}
