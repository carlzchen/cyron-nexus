/** MSW fixtures and handlers for the projects page (used only by this page's tests). */
import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const GROUP_ID = "33333333-3333-4333-8333-333333333333";

export const projectA: Schemas["Project"] = {
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  scenario: "cn_ipo",
  exchange: "sse",
  board: "star",
  external_ref: "100001",
  issuer_key: "sse:100001",
  title: "甲科技股份有限公司",
  group_id: GROUP_ID,
  confidentiality: "normal",
  status: "reviewing",
  status_reason: null,
  degraded_level: 0,
  completeness: "complete",
  current_run_no: 1,
  created_at: "2026-10-20T08:00:00Z",
  updated_at: "2026-10-21T09:30:00Z",
};

export const projectB: Schemas["Project"] = {
  ...projectA,
  id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
  external_ref: "100002",
  issuer_key: "szse:100002",
  title: "乙材料股份有限公司",
  exchange: "szse",
  board: "chinext",
  status: "parsing",
  completeness: "incomplete",
  current_run_no: 2,
  updated_at: "2026-10-22T10:00:00Z",
};

export const projectPage: Schemas["ProjectPage"] = {
  items: [projectA, projectB],
  page: 1,
  size: 20,
  total: 2,
};

export const issuer: Schemas["IssuerCandidate"] = {
  exchange: "sse",
  external_ref: "100001",
  name: "甲科技股份有限公司",
  board: "star",
  audit_status: "已问询",
  sponsor: "示例证券",
  accepted_on: "2026-09-01",
  updated_on: "2026-10-01",
};

export const createdProject: Schemas["Project"] = {
  ...projectA,
  id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
  status: "created",
  current_run_no: 1,
};

export const listProjectsHandler = http.get("/api/v1/projects", () =>
  HttpResponse.json(projectPage),
);

export const searchIssuersHandler = http.get("/api/v1/issuers/search", () =>
  HttpResponse.json<Schemas["IssuerCandidatePage"]>({
    items: [issuer],
    page: 1,
    size: 20,
    total: 1,
  }),
);

export function createProjectHandler(onBody?: (body: unknown) => void) {
  return http.post("/api/v1/projects", async ({ request }) => {
    const body = await request.json();
    onBody?.(body);
    return HttpResponse.json(createdProject, { status: 201 });
  });
}

export const projectExistsProblem: Schemas["ProjectExistsProblem"] = {
  type: "https://nexus.local/errors/project_exists",
  title: "项目已存在",
  status: 409,
  code: "PROJECT_EXISTS",
  detail: "该机构已有该发行人的项目",
  trace_id: "0123456789abcdef0123456789abcdef",
};
