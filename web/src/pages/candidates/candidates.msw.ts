import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const CANDIDATE_PROJECT_ID = "a2222222-2222-4222-8222-222222222222";

export function makeCandidate(overrides: Partial<Schemas["Candidate"]> = {}): Schemas["Candidate"] {
  return {
    id: "c1111111-1111-4111-8111-111111111111",
    kind: "possibly_same_person",
    entity_a: {
      id: "e1111111-1111-4111-8111-111111111111",
      kind: "person",
      name: "张三",
    },
    entity_b: {
      id: "e2222222-2222-4222-8222-222222222222",
      kind: "person",
      name: "张三",
    },
    confidence: "0.92",
    evidence: [
      { reason: "same_employer", detail: "均任职于甲公司" },
      { reason: "same_birth_year", detail: "均出生于 1980 年" },
    ],
    status: "pending",
    ...overrides,
  };
}

export function makeCandidateReviewResult(
  overrides: Partial<Schemas["CandidateReviewResult"]> = {},
): Schemas["CandidateReviewResult"] {
  return {
    review: {
      id: "d1111111-1111-4111-8111-111111111111",
      target_type: "entity_candidate",
      target_id: "c1111111-1111-4111-8111-111111111111",
      decision: "confirm",
      dismiss_category: null,
      reason: "确认同一人",
      reviewer: {
        user_id: "c2222222-2222-4222-8222-222222222222",
        display_name: "复核人",
      },
      created_at: "2026-10-25T09:00:00Z",
    },
    flags_created: 2,
    flags_retired: 1,
    ...overrides,
  };
}

export function candidateListHandler(items: Schemas["Candidate"][], total = items.length) {
  return http.get("/api/v1/projects/:project_id/candidates", ({ request }) => {
    const url = new URL(request.url);
    const status = url.searchParams.get("status");
    const filtered = status === null ? items : items.filter((item) => item.status === status);
    return HttpResponse.json({
      items: filtered,
      page: Number(url.searchParams.get("page") ?? "1"),
      size: Number(url.searchParams.get("size") ?? "20"),
      total: status === null ? total : filtered.length,
    });
  });
}

export function candidateReviewHandler(
  onReview: (body: Schemas["CandidateReviewCreate"]) => void = () => undefined,
  result: Schemas["CandidateReviewResult"] = makeCandidateReviewResult(),
) {
  return http.post("/api/v1/projects/:project_id/candidates/:candidate_id/reviews", async ({ request }) => {
    const body = (await request.json()) as Schemas["CandidateReviewCreate"];
    onReview(body);
    return HttpResponse.json(result, { status: 201 });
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
