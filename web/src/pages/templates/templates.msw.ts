/** MSW fixtures and handlers for the templates page (used only by this page's tests). */
import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

const CREATED_AT = "2026-10-20T08:00:00Z";

function uuid(n: number): string {
  return `${String(n).padStart(8, "0")}-0000-4000-8000-000000000000`;
}

export const sacIpoTemplate: Schemas["Template"] = {
  id: uuid(1),
  code: "sac_ipo",
  kind: "sac_ipo",
  name: "中证协首次公开发行底稿模板",
  version: 2,
  is_builtin: true,
  status: "validated",
  placeholders: [
    "{{ item.5-12-1-1.body }}",
    "{{ item.5-12-14.body }}",
    "{{ project.title }}",
  ],
  created_at: CREATED_AT,
};

export const cicpaTemplate: Schemas["Template"] = {
  id: uuid(2),
  code: "cicpa_1323",
  kind: "cicpa_1323",
  name: "审计准则 1323 关联方模板",
  version: 1,
  is_builtin: true,
  status: "validated",
  placeholders: ["{{ item.related_party.name }}", "{{ item.transaction.type }}"],
  created_at: CREATED_AT,
};

export const kybTemplate: Schemas["Template"] = {
  id: uuid(3),
  code: "kyb_ubo",
  kind: "kyb_ubo",
  name: "银行 KYB 受益所有人模板",
  version: 1,
  is_builtin: true,
  status: "validated",
  placeholders: ["{{ item.ubo.name }}", "{{ item.ubo.ratio }}"],
  created_at: CREATED_AT,
};

export const genericTemplate: Schemas["Template"] = {
  id: uuid(4),
  code: "generic_dd",
  kind: "generic_dd",
  name: "通用尽调报告模板",
  version: 1,
  is_builtin: true,
  status: "validated",
  placeholders: ["{{ project.title }}"],
  created_at: CREATED_AT,
};

export const customTemplate: Schemas["Template"] = {
  id: uuid(5),
  code: "org_dd_v2",
  kind: "custom",
  name: "本机构尽调报告模板",
  version: 2,
  is_builtin: false,
  status: "validated",
  placeholders: [
    "{{ item.1-1-4.body }}",
    "{{ item.1-1-4.status }}",
    "{{ item.2-3-7-3.body }}",
  ],
  created_at: CREATED_AT,
};

export const builtinTemplates: Schemas["Template"][] = [
  sacIpoTemplate,
  cicpaTemplate,
  kybTemplate,
  genericTemplate,
];

export const defaultTemplates: Schemas["Template"][] = [...builtinTemplates, customTemplate];

export function templatePage(items: Schemas["Template"][]): Schemas["TemplatePage"] {
  return { items, page: 1, size: 50, total: items.length };
}

export type UploadCapture = {
  code: string;
  name: string;
  mapping: string;
  fileName: string;
};

type MultipartField = { name: string; value: string; filename?: string };

/**
 * Minimal multipart parser for the MSW mock.
 *
 * `Request.formData()` is broken for intercepted requests in this Node/undici
 * version (the body is a plain byte stream), so the mock parses the fields it
 * needs directly. The app still sends a standards-compliant multipart body.
 */
function parseMultipart(body: string, contentType: string): MultipartField[] {
  const boundaryMatch = /boundary=(?:"([^"]+)"|([^;]+))/.exec(contentType);
  const boundary = (boundaryMatch?.[1] ?? boundaryMatch?.[2])?.trim();
  if (!boundary) return [];

  const fields: MultipartField[] = [];
  for (const rawPart of body.split(`--${boundary}`)) {
    const part = rawPart.replace(/^\r\n/, "");
    if (!part || part === "--\r\n" || part === "--") continue;
    const headerEnd = part.indexOf("\r\n\r\n");
    if (headerEnd < 0) continue;
    const headers = part.slice(0, headerEnd);
    const name = /name="([^"]*)"/.exec(headers)?.[1];
    if (!name) continue;
    const value = part.slice(headerEnd + 4).replace(/\r\n$/, "");
    const filename = /filename="([^"]*)"/.exec(headers)?.[1];
    fields.push(filename ? { name, value, filename } : { name, value });
  }
  return fields;
}

/** Stateful handlers: uploads append to the list and deletes remove from it. */
export function templateServer(initial: Schemas["Template"][] = defaultTemplates) {
  const state = { items: [...initial] };
  const uploads: UploadCapture[] = [];

  const handlers = [
    http.get("/api/v1/templates", () => HttpResponse.json(templatePage(state.items))),
    http.post("/api/v1/templates", async ({ request }) => {
      const contentType = request.headers.get("content-type") ?? "";
      const fields = parseMultipart(await request.text(), contentType);
      const field = (name: string) => fields.find((item) => item.name === name)?.value ?? "";
      const code = field("code");
      const name = field("name");
      const mapping = field("mapping");
      const fileName = fields.find((item) => item.name === "file")?.filename ?? "";
      uploads.push({ code, name, mapping, fileName });

      const created: Schemas["Template"] = {
        id: uuid(90),
        code,
        kind: "custom",
        name,
        version: 1,
        is_builtin: false,
        status: "validated",
        placeholders: mapping.match(/\{\{[^}]+\}\}/g) ?? [],
        created_at: "2026-10-26T10:00:00Z",
      };
      state.items = [...state.items, created];
      return HttpResponse.json(created, { status: 201 });
    }),
    http.delete("/api/v1/templates/:templateId", ({ params }) => {
      const templateId = String(params.templateId);
      const target = state.items.find((item) => item.id === templateId);
      if (!target) {
        return HttpResponse.json(
          {
            type: "https://nexus.local/errors/template_not_found",
            title: "模板不存在",
            status: 404,
            code: "TEMPLATE_NOT_FOUND",
            trace_id: "0123456789abcdef0123456789abcdef",
          },
          { status: 404 },
        );
      }
      if (target.is_builtin) {
        return HttpResponse.json(
          {
            type: "https://nexus.local/errors/forbidden",
            title: "内置模板不能删除",
            status: 403,
            code: "FORBIDDEN",
            trace_id: "0123456789abcdef0123456789abcdef",
          },
          { status: 403 },
        );
      }
      state.items = state.items.filter((item) => item.id !== templateId);
      return new HttpResponse(null, { status: 204 });
    }),
  ];

  return { state, uploads, handlers };
}

export function templatesListHandler(items: Schemas["Template"][] = defaultTemplates) {
  return http.get("/api/v1/templates", () => HttpResponse.json(templatePage(items)));
}

export const listTemplatesHandler = templatesListHandler();

/** 422 TEMPLATE_INVALID with the per-placeholder shape from the task description. */
export const templateInvalidProblem = {
  type: "https://nexus.local/errors/template_invalid",
  title: "模板定义无效",
  status: 422,
  code: "TEMPLATE_INVALID",
  detail: "有 2 个占位符没有对应的映射项",
  trace_id: "0123456789abcdef0123456789abcdef",
  errors: [
    { placeholder: "{{ item.5-12-14.body }}", message: "占位符未在映射 YAML 中定义" },
    { placeholder: "{{ item.5-12-14.status }}", message: "占位符未在映射 YAML 中定义" },
  ],
};

export const yamlSyntaxProblem = {
  ...templateInvalidProblem,
  detail: "映射 YAML 无法解析",
  errors: [{ placeholder: "mapping", message: "YAML 解析失败：第 3 行缺少冒号" }],
};

export type TemplateInvalidProblem = typeof templateInvalidProblem;

export function templateInvalidHandler(problem: TemplateInvalidProblem = templateInvalidProblem) {
  return http.post("/api/v1/templates", () => HttpResponse.json(problem, { status: 422 }));
}
