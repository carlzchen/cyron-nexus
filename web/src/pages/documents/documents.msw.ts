import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const PROJECT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
export const DOCUMENT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
export const QUOTE_TEXT = "公司控股股东、实际控制人不存在重大不确定性。";

export const projectDocumentFixture: Schemas["ProjectDocument"] = {
  id: DOCUMENT_ID,
  source: "sse",
  doc_type: "prospectus_filing",
  title: "示例公司首次公开发行股票招股说明书",
  published_at: "2026-01-15",
  inquiry_round: null,
  page_count: 2,
  parse_status: "parsed",
  is_synthetic: false,
  sha256: "0000000000000000000000000000000000000000000000000000000000000000",
  pages_needing_attention: 0,
};

export const pageOneFixture: Schemas["Page"] = {
  document_id: DOCUMENT_ID,
  page_no: 1,
  printed_page_no: "1-1",
  text: `第一节 释义\n${QUOTE_TEXT}\n本页其余内容。`,
  text_source: "text_layer",
  parser: "pymupdf",
  ocr_engine: null,
  ocr_confidence: null,
  status: "ok",
  image_url: "https://minio.local/nexus/pages/1.png",
};

export const documentListHandler = http.get(`/api/v1/projects/${PROJECT_ID}/documents`, () =>
  HttpResponse.json([projectDocumentFixture]),
);

/** Return the given page for any requested page number. */
export function pageHandler(page: Schemas["Page"]) {
  return http.get(`/api/v1/projects/${PROJECT_ID}/documents/:documentId/pages/:pageNo`, () =>
    HttpResponse.json(page),
  );
}
