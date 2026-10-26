/** MSW fixtures and handlers for the KYB page (used only by this page's tests). */
import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const PROJECT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
export const EXISTING_PROJECT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
export const GROUP_ID = "33333333-3333-4333-8333-333333333333";
export const USCC = "91310000MA1K000001";

export const ISSUER_ENTITY_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
export const HOLDING_ENTITY_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
export const PERSON_LI_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";

export const holdingPath: Schemas["PathStep"][] = [
  {
    edge_key: "edge-company-holds",
    rel_type: "HOLDS",
    src: HOLDING_ENTITY_ID,
    dst: ISSUER_ENTITY_ID,
    src_ref: { id: HOLDING_ENTITY_ID, kind: "company", name: "顶层控股有限公司" },
    dst_ref: { id: ISSUER_ENTITY_ID, kind: "company", name: "示例客户有限公司" },
    provider: "qcc_mcp",
    fact_ids: [],
    props: { ratio: "0.45" },
  },
  {
    edge_key: "edge-person-holds",
    rel_type: "HOLDS",
    src: PERSON_LI_ID,
    dst: HOLDING_ENTITY_ID,
    src_ref: { id: PERSON_LI_ID, kind: "person", name: "李娜" },
    dst_ref: { id: HOLDING_ENTITY_ID, kind: "company", name: "顶层控股有限公司" },
    provider: "qcc_mcp",
    fact_ids: [],
    props: { ratio: "1" },
  },
];

export const ownerLi: Schemas["UboResult"] = {
  id: "owner-li",
  entity_id: ISSUER_ENTITY_ID,
  person_entity_id: PERSON_LI_ID,
  person_name: "李娜",
  ratio: "0.45",
  control_type: "equity_25",
  path: holdingPath,
  incomplete: false,
  missing_note: null,
};

export const ownerWang: Schemas["UboResult"] = {
  ...ownerLi,
  id: "owner-wang",
  person_entity_id: "ffffffff-ffff-4fff-8fff-ffffffffffff",
  person_name: "王强",
  ratio: "0.30",
};

export const ownerZhang: Schemas["UboResult"] = {
  ...ownerLi,
  id: "owner-zhang",
  person_entity_id: "12121212-1212-4212-8212-121212121212",
  person_name: "张伟",
  ratio: "0.10",
  control_type: "concert_action",
};

/** AC1: two owners above 25% plus one acting-in-concert owner, deliberately unsorted. */
export const ownersPage: Schemas["UboResultPage"] = {
  items: [ownerZhang, ownerLi, ownerWang],
  incomplete: false,
  computed_at: "2026-10-25T08:00:00Z",
};

/** AC3: the fallback senior manager has no linked person entity. */
export const fallbackOwner: Schemas["UboResult"] = {
  ...ownerZhang,
  id: "owner-fallback",
  person_entity_id: null,
  person_name: "赵敏",
  ratio: "0.15",
  control_type: "senior_management_fallback",
  path: [],
};

export const fallbackPage: Schemas["UboResultPage"] = {
  items: [ownerLi, fallbackOwner],
  incomplete: false,
  computed_at: "2026-10-25T08:00:00Z",
};

/** AC2: chain broken after the first layer, but already computed owners stay visible. */
export const incompleteOwner: Schemas["UboResult"] = {
  ...ownerWang,
  id: "owner-incomplete",
  person_name: "陈静",
  ratio: "0.20",
  incomplete: true,
  missing_note: "第 2 层股东未在公开数据中披露",
};

export const incompletePage: Schemas["UboResultPage"] = {
  items: [ownerLi, incompleteOwner],
  incomplete: true,
  computed_at: "2026-10-25T08:00:00Z",
};

/** Edge case: 0% owner is not listed but counted as 未识别. */
export const zeroRatioOwner: Schemas["UboResult"] = {
  ...ownerZhang,
  id: "owner-zero",
  person_entity_id: null,
  person_name: "无法识别主体",
  ratio: "0",
  control_type: "senior_management_fallback",
  path: [],
};

export const zeroRatioPage: Schemas["UboResultPage"] = {
  items: [ownerLi, zeroRatioOwner, ownerWang],
  incomplete: false,
  computed_at: "2026-10-25T08:00:00Z",
};

/** Edge case: a direct holding has no intermediate path steps. */
export const directPathPage: Schemas["UboResultPage"] = {
  items: [{ ...ownerLi, path: [] }],
  incomplete: false,
  computed_at: "2026-10-25T08:00:00Z",
};

export const computation: Schemas["UboComputation"] = {
  entity_id: ISSUER_ENTITY_ID,
  owners: [ownerLi, ownerWang],
  incomplete: false,
  cycles_truncated: true,
  layers: { qcc_mcp: 2 },
};

export const createdProject: Schemas["Project"] = {
  id: PROJECT_ID,
  scenario: "kyb",
  exchange: null,
  board: null,
  external_ref: null,
  issuer_key: `uscc:${USCC}`,
  title: "示例客户有限公司",
  group_id: GROUP_ID,
  confidentiality: "normal",
  status: "created",
  status_reason: null,
  degraded_level: 0,
  completeness: "incomplete",
  current_run_no: 1,
  created_at: "2026-10-25T08:00:00Z",
  updated_at: "2026-10-25T08:00:00Z",
};

export const projectExistsProblem: Schemas["ProjectExistsProblem"] = {
  type: "https://nexus.local/errors/project_exists",
  title: "项目已存在",
  status: 409,
  code: "PROJECT_EXISTS",
  detail: "本机构已有该统一社会信用代码的未删除项目",
  trace_id: "0123456789abcdef0123456789abcdef",
  existing_project_id: EXISTING_PROJECT_ID,
};

export function uboHandler(page: Schemas["UboResultPage"]) {
  return http.get("/api/v1/kyb/projects/:project_id/ubo", () => HttpResponse.json(page));
}

export function computeUboHandler(
  result: Schemas["UboComputation"] = computation,
  onCall?: () => void,
) {
  return http.post("/api/v1/kyb/projects/:project_id/ubo", () => {
    onCall?.();
    return HttpResponse.json(result);
  });
}

export function createKybHandler(onBody?: (body: unknown) => void) {
  return http.post("/api/v1/kyb/projects", async ({ request }) => {
    const body = await request.json();
    onBody?.(body);
    return HttpResponse.json(createdProject, { status: 201 });
  });
}
