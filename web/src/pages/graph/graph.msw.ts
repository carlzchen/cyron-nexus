import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

/** Stable ids used by both the page test and the MSW fixtures. */
export const PROJECT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
export const ISSUER_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
export const PERSON_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
export const WEAK_EDGE_KEY = "edge-holds-zhang";
export const STRONG_EDGE_KEY = "edge-director-zhang";

export const subgraphFixture: Schemas["Subgraph"] = {
  nodes: [
    {
      id: ISSUER_ID,
      kind: "company",
      name: "示例科技股份有限公司",
      uscc: "91310000MA1K000001",
      is_issuer: true,
      is_private: false,
    },
    {
      id: PERSON_ID,
      kind: "person",
      name: "张某",
      uscc: null,
      is_issuer: false,
      is_private: false,
    },
  ],
  edges: [
    {
      edge_key: WEAK_EDGE_KEY,
      rel_type: "HOLDS",
      src: PERSON_ID,
      dst: ISSUER_ID,
      strength: "weak",
      provider: "document",
      as_of: "2025-12-31",
      props: { ratio: "5.00" },
    },
    {
      edge_key: STRONG_EDGE_KEY,
      rel_type: "DIRECTOR_OF",
      src: PERSON_ID,
      dst: ISSUER_ID,
      strength: "strong",
      provider: "document",
      as_of: null,
      props: {},
    },
  ],
  backend: "neo4j",
  truncated: false,
};

export const edgeEvidenceFixture: Schemas["EdgeEvidence"] = {
  edge: subgraphFixture.edges[0],
  facts: [
    {
      id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
      kind: "shareholder",
      subject: {
        id: PERSON_ID,
        kind: "person",
        name: "张某",
        uscc: null,
      },
      object: {
        id: ISSUER_ID,
        kind: "company",
        name: "示例科技股份有限公司",
        uscc: "91310000MA1K000001",
      },
      payload: { holder: "张某", ratio: "5.00" },
      quote: {
        document_id: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
        document_title: "示例科技股份有限公司招股说明书",
        page_start: 12,
        page_end: 13,
        printed_page: "10-11",
        text: "张某持有发行人 5% 的股份。",
      },
      verify_status: "verified",
      similarity: null,
      conflict: false,
      model: "deepseek-chat",
      prompt_version: "shareholder.v1",
      created_at: "2026-10-01T00:00:00Z",
    },
  ],
  registry: [
    {
      provider: "qcc_mcp",
      fact_kind: "shareholder",
      queried_at: "2026-10-02T00:00:00Z",
      summary: { source: "qcc_mcp", status: "ok" },
    },
  ],
};

/** MSW handlers for the graph page; tests register them with server.use(...). */
export const graphHandlers = [
  http.get("/api/v1/projects/:project_id/graph", () => HttpResponse.json(subgraphFixture)),
  http.get("/api/v1/projects/:project_id/graph/edges/:edge_key", () => HttpResponse.json(edgeEvidenceFixture)),
];
