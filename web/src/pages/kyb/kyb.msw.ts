import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const KYB_PROJECT_ID = "a2111111-1111-4111-8111-111111111111";
export const KYB_GROUP_ID = "33333333-3333-4333-8333-333333333333";
export const KYB_ENTITY_ID = "a3111111-1111-4111-8111-111111111111";
export const KYB_VALID_USCC = "91310000MA1FL0QAX7";

const URI_A = "a4111111-1111-4111-8111-111111111111";
const URI_B = "a5111111-1111-4111-8111-111111111111";
export const URI_PERSON = "a6111111-1111-4111-8111-111111111111";

export function makePathStep(overrides: Partial<Schemas["PathStep"]> = {}): Schemas["PathStep"] {
  return {
    edge_key: "1".repeat(64),
    rel_type: "HOLDS",
    src: URI_PERSON,
    dst: URI_A,
    src_ref: { id: URI_PERSON, kind: "person", name: "张三" },
    dst_ref: { id: URI_A, kind: "company", name: "持股平台甲" },
    provider: "document",
    fact_ids: [],
    props: { ratio: "0.6" },
    ...overrides,
  };
}

/** 张三 → 持股平台甲 60% → 目标公司 50% = 30%. */
export function makeHoldPath(): Schemas["PathStep"][] {
  return [
    makePathStep(),
    makePathStep({
      edge_key: "2".repeat(64),
      src: URI_A,
      dst: URI_B,
      src_ref: { id: URI_A, kind: "company", name: "持股平台甲" },
      dst_ref: { id: URI_B, kind: "company", name: "目标公司" },
      props: { ratio: "0.5" },
    }),
  ];
}

export function makeUboResult(overrides: Partial<Schemas["UboResult"]> = {}): Schemas["UboResult"] {
  return {
    id: "b1111111-1111-4111-8111-111111111111",
    entity_id: URI_B,
    person_entity_id: URI_PERSON,
    person_name: "张三",
    ratio: "0.3",
    control_type: "equity_25",
    path: makeHoldPath(),
    incomplete: false,
    missing_note: null,
    ...overrides,
  };
}

export function makeUboPage(
  items: Schemas["UboResult"][],
  overrides: Partial<Schemas["UboResultPage"]> = {},
): Schemas["UboResultPage"] {
  return {
    items,
    incomplete: false,
    computed_at: "2026-10-25T08:00:00Z",
    ...overrides,
  };
}

export function makeUboComputation(
  owners: Schemas["UboResult"][],
  overrides: Partial<Schemas["UboComputation"]> = {},
): Schemas["UboComputation"] {
  return {
    entity_id: KYB_ENTITY_ID,
    owners,
    incomplete: false,
    cycles_truncated: false,
    layers: { document: 2 },
    ...overrides,
  };
}

export function makeProject(overrides: Partial<Schemas["Project"]> = {}): Schemas["Project"] {
  return {
    id: KYB_PROJECT_ID,
    scenario: "kyb",
    exchange: null,
    board: null,
    external_ref: null,
    issuer_key: `kyb:${KYB_VALID_USCC}`,
    title: "某某科技有限公司",
    group_id: KYB_GROUP_ID,
    confidentiality: "normal",
    status: "created",
    status_reason: null,
    degraded_level: 0,
    completeness: "complete",
    current_run_no: 1,
    created_at: "2026-10-25T08:00:00Z",
    updated_at: "2026-10-25T08:00:00Z",
    ...overrides,
  };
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

export function uboPageHandler(page: Schemas["UboResultPage"]) {
  return http.get("/api/v1/kyb/projects/:project_id/ubo", () => HttpResponse.json(page));
}

export function recomputeHandler(
  computation: Schemas["UboComputation"],
  onCall: () => void = () => undefined,
) {
  return http.post("/api/v1/kyb/projects/:project_id/ubo", () => {
    onCall();
    return HttpResponse.json(computation);
  });
}

export function createKybHandler(
  onCreate: (body: Schemas["KybProjectCreate"]) => void = () => undefined,
) {
  return http.post("/api/v1/kyb/projects", async ({ request }) => {
    const body = (await request.json()) as Schemas["KybProjectCreate"];
    onCreate(body);
    return HttpResponse.json(
      makeProject({
        id: KYB_PROJECT_ID,
        title: body.title ?? body.company_name ?? "KYB 项目",
        issuer_key: `kyb:${body.uscc}`,
        group_id: body.group_id,
      }),
      { status: 201 },
    );
  });
}

export function createKybConflictHandler(existingProjectId: string) {
  const problem: Schemas["ProjectExistsProblem"] = {
    ...makeProblem("PROJECT_EXISTS", 409, "同一机构同一统一社会信用代码的 KYB 项目已存在"),
    existing_project_id: existingProjectId,
  };
  return http.post("/api/v1/kyb/projects", () => HttpResponse.json(problem, { status: 409 }));
}
