import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";
import { meFixture } from "@/test/msw/handlers";

export const EXPORT_PROJECT_ID = "a2222222-2222-4222-8222-222222222222";
export const REVIEWER_USER_ID = meFixture.user_id;
export const TEMPLATE_ID = "b2222222-2222-4222-8222-222222222222";

export const reviewerMember: Schemas["ProjectMember"] = {
  id: "c2222222-2222-4222-8222-222222222222",
  user_id: REVIEWER_USER_ID,
  display_name: "复核人",
  member_role: "reviewer",
  created_at: "2026-10-20T08:00:00Z",
};

export const analystMember: Schemas["ProjectMember"] = {
  ...reviewerMember,
  id: "c3333333-3333-4333-8333-333333333333",
  member_role: "analyst",
};

export const templatesPage: Schemas["TemplatePage"] = {
  items: [
    {
      id: TEMPLATE_ID,
      code: "sac_ipo",
      kind: "sac_ipo",
      name: "中证协 IPO 底稿",
      version: 1,
      is_builtin: true,
      status: "validated",
      placeholders: ["issuer_name", "project_title"],
      created_at: "2026-10-01T08:00:00Z",
    },
  ],
  page: 1,
  size: 20,
  total: 1,
};

export function makeExport(overrides: Partial<Schemas["Export"]> = {}): Schemas["Export"] {
  return {
    id: "d2222222-2222-4222-8222-222222222222",
    project_id: EXPORT_PROJECT_ID,
    template_id: TEMPLATE_ID,
    template_code: "sac_ipo",
    template_version: 1,
    status: "pending",
    degraded_level: 0,
    item_counts: { generated: 3, manual_required: 1, not_applicable: 1 },
    manifest_sha256: null,
    error: null,
    approved_by: null,
    approved_at: null,
    created_at: "2026-10-24T08:00:00Z",
    updated_at: "2026-10-24T08:00:00Z",
    ...overrides,
  };
}

export function makeItem(overrides: Partial<Schemas["ExportItem"]> = {}): Schemas["ExportItem"] {
  return {
    code: "5-12-1-1",
    title: "发行人基本情况",
    status: "generated",
    reason: null,
    object_key: "5-12-1-1.docx",
    sha256: "a".repeat(64),
    sort_order: 1,
    ...overrides,
  };
}

export function makeManifest(overrides: Partial<Schemas["ExportManifest"]> = {}): Schemas["ExportManifest"] {
  const items = overrides.items ?? [makeItem()];
  const files =
    overrides.files ??
    items
      .filter((item) => item.object_key !== null && item.object_key !== undefined && item.sha256 !== null)
      .map((item) => ({
        path: item.object_key as string,
        sha256: item.sha256 as string,
        bytes: 1024,
      }));

  return {
    manifest_sha256: "f".repeat(64),
    generated_at: "2026-10-25T08:00:00Z",
    template_code: "sac_ipo",
    template_version: 1,
    rule_set_versions: { cn_ipo: "1.0.0" },
    degraded_level: 0,
    download_url: "https://example.test/exports/sac-ipo.zip?token=one",
    ...overrides,
    items,
    files,
  };
}

export function exportListHandler(items: Schemas["Export"][], total = items.length) {
  return http.get("/api/v1/projects/:project_id/exports", () =>
    HttpResponse.json({ items, page: 1, size: 20, total }),
  );
}

export function exportDetailHandler(record: Schemas["Export"]) {
  return http.get("/api/v1/projects/:project_id/exports/:export_id", () => HttpResponse.json(record));
}

export function exportManifestHandler(
  manifest: Schemas["ExportManifest"],
  onRequest?: () => void,
) {
  return http.get("/api/v1/projects/:project_id/exports/:export_id/manifest", () => {
    onRequest?.();
    return HttpResponse.json(manifest);
  });
}

export function approveExportHandler(
  record: Schemas["Export"],
  onApprove?: (body: Schemas["ReasonBody"]) => void,
) {
  return http.post(new RegExp("/api/v1/projects/[^/]+/exports/[^/]+:approve$"), async ({ request }) => {
    const body = (await request.json()) as Schemas["ReasonBody"];
    onApprove?.(body);
    return HttpResponse.json(record);
  });
}

export function projectMembersHandler(members: Schemas["ProjectMember"][]) {
  return http.get("/api/v1/projects/:project_id/members", () => HttpResponse.json(members));
}

export function templatesHandler(page: Schemas["TemplatePage"] = templatesPage) {
  return http.get("/api/v1/templates", () => HttpResponse.json(page));
}

export function meHandler(roles: Schemas["Role"][]) {
  return http.get("/api/v1/me", () => HttpResponse.json({ ...meFixture, roles }));
}

export function makeProblem(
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
