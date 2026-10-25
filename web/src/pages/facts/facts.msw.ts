import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const PROJECT_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
export const VERIFIED_DOCUMENT_ID = "44444444-4444-4444-8444-444444444444";
export const UNVERIFIED_DOCUMENT_ID = "55555555-5555-4555-8555-555555555555";

const ISSUER: Schemas["EntityRef"] = {
  id: "33333333-3333-4333-8333-333333333333",
  kind: "company",
  name: "示例科技股份有限公司",
  uscc: "91310000MA1K000000",
};

export const verifiedFact: Schemas["Fact"] = {
  id: "11111111-1111-4111-8111-111111111111",
  kind: "shareholder",
  subject: ISSUER,
  object: {
    id: "66666666-6666-4666-8666-666666666666",
    kind: "person",
    name: "张三",
    uscc: null,
  },
  payload: { name: "张三", ratio: "35.00" },
  quote: {
    document_id: VERIFIED_DOCUMENT_ID,
    document_title: "招股说明书（申报稿）",
    page_start: 12,
    page_end: 12,
    printed_page: "1-12",
    text: "张三持有发行人35.00%的股份。",
  },
  verify_status: "verified",
  similarity: "1.0000",
  conflict: false,
  model: "deepseek-chat",
  prompt_version: "shareholder.v1",
  created_at: "2026-10-25T00:00:00Z",
};

export const unverifiedFact: Schemas["Fact"] = {
  id: "22222222-2222-4222-8222-222222222222",
  kind: "officer",
  subject: ISSUER,
  object: {
    id: "77777777-7777-4777-8777-777777777777",
    kind: "person",
    name: "李四",
    uscc: null,
  },
  payload: { name: "李四", position: "董事" },
  quote: {
    document_id: UNVERIFIED_DOCUMENT_ID,
    document_title: "问询回复",
    page_start: 3,
    page_end: 4,
    printed_page: "2-3",
    text: "李四担任发行人董事，任期自2024年起。",
  },
  verify_status: "unverified",
  similarity: "82.4000",
  conflict: false,
  model: "deepseek-chat",
  prompt_version: "officer.v1",
  created_at: "2026-10-25T00:00:00Z",
};

/** Facts handler that honours the `verify_status` / `kind` filters and reports each request URL. */
export function factsHandler(onRequest?: (url: URL) => void) {
  return http.get(`/api/v1/projects/${PROJECT_ID}/facts`, ({ request }) => {
    const url = new URL(request.url);
    onRequest?.(url);

    const verifyStatus = url.searchParams.get("verify_status");
    const kind = url.searchParams.get("kind");
    const items = [verifiedFact, unverifiedFact].filter(
      (fact) =>
        (verifyStatus === null || fact.verify_status === verifyStatus) &&
        (kind === null || fact.kind === kind),
    );

    return HttpResponse.json({
      items,
      page: Number(url.searchParams.get("page") ?? "1"),
      size: Number(url.searchParams.get("size") ?? "20"),
      total: items.length,
    });
  });
}
