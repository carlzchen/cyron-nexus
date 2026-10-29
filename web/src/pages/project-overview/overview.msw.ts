/** MSW fixtures and handlers for the project overview page. */
import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const PROJECT_ID = "p1";

export const failedTask: Schemas["PipelineTask"] = {
  id: "t1",
  run_no: 2,
  step: "parse",
  document: { id: "d1", title: "招股说明书（申报稿）" },
  error_code: "parse_failed",
  task_key: "parse:d1",
  status: "failed",
  attempts: 2,
  last_error: "解析失败：扫描页无法识别",
  started_at: "2026-10-22T09:00:00Z",
  finished_at: "2026-10-22T09:05:00Z",
  created_at: "2026-10-22T08:59:00Z",
  updated_at: "2026-10-22T09:05:00Z",
};

export const projectCounts: Schemas["ProjectCounts"] = {
  documents: 3,
  documents_parsed: 2,
  documents_extracted: 2,
  flags_unacknowledged: 1,
  facts: 42,
  flags_open: 2,
  flags_total: 3,
  candidates_pending: 0,
  tasks_failed: 1,
};

export const projectIncomplete: Schemas["ProjectDetail"] = {
  id: PROJECT_ID,
  scenario: "cn_ipo",
  exchange: "sse",
  board: "star",
  external_ref: "100001",
  issuer_key: "sse:100001",
  title: "甲科技股份有限公司",
  group_id: "33333333-3333-4333-8333-333333333333",
  confidentiality: "normal",
  status: "reviewing",
  status_reason: null,
  degraded_level: 1,
  completeness: "incomplete",
  current_run_no: 2,
  created_at: "2026-10-20T08:00:00Z",
  updated_at: "2026-10-22T09:30:00Z",
  issuer_entity_id: null,
  counts: projectCounts,
};

export const projectComplete: Schemas["ProjectDetail"] = {
  ...projectIncomplete,
  completeness: "complete",
  status: "reviewing",
  degraded_level: 0,
  counts: { ...projectCounts, tasks_failed: 0 },
};

export const projectRunning: Schemas["ProjectDetail"] = {
  ...projectIncomplete,
  status: "parsing",
  completeness: "complete",
  counts: { ...projectCounts, tasks_failed: 0 },
};

export const projectIssues: Schemas["ProjectIssues"] = {
  completeness: "incomplete",
  missing_documents: [
    {
      title: "问询回复（第一轮）",
      url: "https://example.test/inquiry.pdf",
      reason: "http_error",
      run_no: 2,
    },
  ],
  failed_tasks: [failedTask],
  skipped_tasks: [],
  pages_needing_attention: [],
  degrade_reasons: [
    {
      level: 1,
      component: "model_server",
      reason: "向量服务不可用，已跳过 embedding",
      at: "2026-10-22T09:00:00Z",
    },
  ],
};

export const statusHistory: Schemas["StatusChange"][] = [
  {
    from_status: "created",
    to_status: "ingesting",
    reason: null,
    actor: "alice",
    created_at: "2026-10-20T08:01:00Z",
  },
  {
    from_status: "ruling",
    to_status: "reviewing",
    reason: "等待复核",
    actor: "pipeline",
    created_at: "2026-10-22T09:30:00Z",
  },
];

export const members: Schemas["ProjectMember"][] = [
  {
    id: "m1",
    user_id: "11111111-1111-4111-8111-111111111111",
    display_name: "测试用户",
    member_role: "analyst",
    created_at: "2026-10-20T08:00:00Z",
  },
];

export const orgUsers: Schemas["OrgUserPage"] = {
  items: [
    {
      user_id: "44444444-4444-4444-8444-444444444444",
      display_name: "复核员",
      email: "reviewer@example.test",
      roles: ["reviewer"],
    },
  ],
  page: 1,
  size: 20,
  total: 1,
};

export function projectDetailHandler(detail: Schemas["ProjectDetail"]) {
  return http.get(`/api/v1/projects/${PROJECT_ID}`, () => HttpResponse.json(detail));
}

export const issuesHandler = http.get(`/api/v1/projects/${PROJECT_ID}/issues`, () =>
  HttpResponse.json(projectIssues),
);

export const tasksHandler = http.get(`/api/v1/projects/${PROJECT_ID}/tasks`, () =>
  HttpResponse.json<Schemas["PipelineTask"][]>([failedTask]),
);

export const emptyTasksHandler = http.get(`/api/v1/projects/${PROJECT_ID}/tasks`, () =>
  HttpResponse.json<Schemas["PipelineTask"][]>([]),
);

export const historyHandler = http.get(`/api/v1/projects/${PROJECT_ID}/history`, () =>
  HttpResponse.json(statusHistory),
);

export const membersHandler = http.get(`/api/v1/projects/${PROJECT_ID}/members`, () =>
  HttpResponse.json(members),
);

export const orgUsersHandler = http.get("/api/v1/org/users", () => HttpResponse.json(orgUsers));

export const retryTaskHandler = http.post(
  new RegExp(`/api/v1/projects/${PROJECT_ID}/tasks/.+:retry$`),
  () => HttpResponse.json({ ...failedTask, id: "t2", status: "queued" }, { status: 202 }),
);

export const skipTaskHandler = http.post(
  new RegExp(`/api/v1/projects/${PROJECT_ID}/tasks/.+:skip$`),
  () => HttpResponse.json({ ...failedTask, status: "skipped" }),
);

export const startRunHandler = http.post(`/api/v1/projects/${PROJECT_ID}/runs`, () =>
  HttpResponse.json(
    { project_id: PROJECT_ID, run_no: 3, status: "ingesting" },
    { status: 202 },
  ),
);

export const cancelRunHandler = http.post(
  new RegExp(`/api/v1/projects/${PROJECT_ID}/runs/current:cancel$`),
  () =>
    HttpResponse.json(
      { project_id: PROJECT_ID, run_no: 2, status: "partial" },
      { status: 202 },
    ),
);

export const completeReviewHandler = http.post(
  new RegExp(`/api/v1/projects/${PROJECT_ID}/review:complete$`),
  () =>
    HttpResponse.json(
      { project_id: PROJECT_ID, run_no: 2, status: "done" },
      { status: 202 },
    ),
);

export const openFlagsProblem: Schemas["Problem"] = {
  type: "https://nexus.local/errors/open_flags_remain",
  title: "仍有未复核核查提示",
  status: 409,
  code: "OPEN_FLAGS_REMAIN",
  detail: "仍有 3 条 open 核查提示未复核",
  trace_id: "0123456789abcdef0123456789abcdef",
};
