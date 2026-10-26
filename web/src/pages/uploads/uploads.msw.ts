import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const PROJECT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
export const OPEN_BATCH_ID = "11111111-1111-4111-8111-111111111111";
export const HISTORY_BATCH_ID = "22222222-2222-4222-8222-222222222222";
export const SYNTHETIC_BATCH_ID = "33333333-3333-4333-8333-333333333333";
export const EXPIRING_BATCH_ID = "44444444-4444-4444-8444-444444444444";
export const FRESH_BATCH_ID = "55555555-5555-4555-8555-555555555555";

export const DOC_PDF_ID = "66666666-6666-4666-8666-666666666666";
export const DOC_XLSX_ID = "77777777-7777-4777-8777-777777777777";
export const DOC_PNG_ID = "88888888-8888-4888-8888-888888888888";

export const UPLOADS_URL = `/api/v1/projects/${PROJECT_ID}/uploads`;

export function uploadedFile(overrides: Partial<Schemas["UploadedFile"]> = {}): Schemas["UploadedFile"] {
  return {
    document_id: DOC_PDF_ID,
    title: "银行流水 2025.pdf",
    doc_type: "bank_statement",
    sha256: "0".repeat(64),
    mime_type: "application/pdf",
    page_count: 12,
    retention_until: "2099-12-31",
    is_synthetic: false,
    parse_status: "parsed",
    ...overrides,
  };
}

export function uploadBatch(overrides: Partial<Schemas["UploadBatch"]> = {}): Schemas["UploadBatch"] {
  const files = overrides.files ?? [uploadedFile()];
  const base: Schemas["UploadBatch"] = {
    id: OPEN_BATCH_ID,
    project_id: PROJECT_ID,
    status: "open",
    note: "发行人财务部 2026-01-10 提供",
    file_count: files.length,
    files,
    created_at: "2026-10-20T08:00:00Z",
  };
  return { ...base, ...overrides, files, file_count: overrides.file_count ?? files.length };
}

export function problemFixture(
  code: Schemas["ErrorCode"],
  status: number,
  detail?: string,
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

export function batchListHandler(batches: Schemas["UploadBatch"][]) {
  return http.get(UPLOADS_URL, () =>
    HttpResponse.json({
      items: batches,
      page: 1,
      size: 50,
      total: batches.length,
    } satisfies Schemas["UploadBatchPage"]),
  );
}

export function batchDetailHandler(batch: Schemas["UploadBatch"]) {
  return http.get(`${UPLOADS_URL}/:batchId`, () => HttpResponse.json(batch));
}

export function uploadAcceptedHandler(batch: Schemas["UploadBatch"]) {
  return http.post(UPLOADS_URL, () => HttpResponse.json(batch, { status: 202 }));
}

export function uploadProblemHandler(code: Schemas["ErrorCode"], status: number, detail?: string) {
  return http.post(UPLOADS_URL, () => HttpResponse.json(problemFixture(code, status, detail), { status }));
}
