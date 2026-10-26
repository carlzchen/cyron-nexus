/**
 * MSW fixtures/handlers for the in-project Q&A page.
 *
 * Everything is local to `pages/qa/` so page tests can be run in parallel with
 * the other frontend workers without touching the shared handler registry.
 */
import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const QA_PROJECT_ID = "a1111111-1111-4111-8111-111111111111";
export const QA_SESSION_ID = "5e551111-1111-4111-8111-111111111111";
export const QA_FLAG_ID = "f1111111-1111-4111-8111-111111111111";
export const QA_DOCUMENT_ID = "d1111111-1111-4111-8111-111111111111";

const API = "/api/v1";

export function makeSession(overrides: Partial<Schemas["QaSession"]> = {}): Schemas["QaSession"] {
  return {
    id: QA_SESSION_ID,
    project_id: QA_PROJECT_ID,
    flag_id: null,
    title: "客户与发行人关系",
    created_at: "2026-10-25T08:00:00Z",
    ...overrides,
  };
}

export function makeCitation(overrides: Partial<Schemas["QaCitation"]> = {}): Schemas["QaCitation"] {
  return {
    document_id: QA_DOCUMENT_ID,
    document_title: "招股说明书（注册稿）",
    page_start: 12,
    page_end: 12,
    quote: "甲公司的董事乙同时持有客户丙 30% 的股权。",
    chunk_id: null,
    ...overrides,
  };
}

export function makeMessage(overrides: Partial<Schemas["QaMessage"]> = {}): Schemas["QaMessage"] {
  return {
    id: "5e551111-2222-4222-8222-222222222222",
    session_id: QA_SESSION_ID,
    role: "assistant",
    content: "甲公司的董事乙同时持有客户丙 30% 的股权。客户丙与发行人的交易金额为 1,200 万元。",
    rewritten_query: null,
    linked_entities: [],
    citations: [
      makeCitation(),
      makeCitation({
        page_start: 31,
        page_end: 31,
        quote: "客户丙与发行人的交易金额为 1,200 万元。",
      }),
    ],
    dropped_sentences: 0,
    degraded_level: 0,
    created_at: "2026-10-25T08:01:00Z",
    ...overrides,
  };
}

export function makeRuleRun(overrides: Partial<Schemas["RuleRunSummary"]> = {}): Schemas["RuleRunSummary"] {
  return {
    rule_run_id: "b1111111-1111-4111-8111-111111111111",
    rule_set_code: "cn_ipo",
    rule_set_version: "1.0.0",
    status: "succeeded",
    backend: "neo4j",
    degraded_level: 0,
    started_at: "2026-10-25T07:00:00Z",
    finished_at: "2026-10-25T07:05:00Z",
    coverage: [
      {
        rule_id: "CN-01",
        title: "客户供应商强关系",
        targets: 5,
        targets_with_data: 3,
        hits: 1,
        data_insufficient: 0,
        layers: { document: 4, fixture: 1 },
      },
      {
        rule_id: "CN-04",
        title: "客户同时为供应商",
        targets: 2,
        targets_with_data: 0,
        hits: 0,
        data_insufficient: 1,
        layers: {},
      },
    ],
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

export type QaAskError = {
  status: number;
  problem: Schemas["Problem"];
};

export type QaHandlerOptions = {
  sessions?: Schemas["QaSession"][];
  messages?: Schemas["QaMessage"][];
  /** null → GET rule-runs/latest answers 404 RULE_RUN_NOT_FOUND. */
  ruleRun?: Schemas["RuleRunSummary"] | null;
  /** Reply returned by POST .../messages. Defaults to one user + one assistant message. */
  askReply?: (question: string, sessionId: string, createdId: string) => Schemas["QaMessage"][];
  /** When set, POST .../messages fails with this problem+json. */
  askError?: QaAskError;
  onAsk?: (body: Schemas["QaAsk"], sessionId: string) => void;
  onCreateSession?: (body: Schemas["QaSessionCreate"]) => void;
};

/**
 * Build the handlers the page needs. POSTs mutate the closure state so the
 * follow-up GET (if React Query refetches) stays consistent with the reply.
 */
export function qaHandlers(options: QaHandlerOptions = {}) {
  const sessions = [...(options.sessions ?? [])];
  const messages = [...(options.messages ?? [])];
  let nextSession = 0;
  let nextMessage = 0;

  const sessionPath = `${API}/projects/:project_id/qa/sessions`;
  const messagePath = `${API}/projects/:project_id/qa/sessions/:session_id/messages`;

  const handlers = [
    http.get(sessionPath, () =>
      HttpResponse.json({
        items: sessions,
        page: 1,
        size: 20,
        total: sessions.length,
      }),
    ),

    http.post(sessionPath, async ({ request }) => {
      const body = (await request.json()) as Schemas["QaSessionCreate"];
      options.onCreateSession?.(body);
      nextSession += 1;
      const session = makeSession({
        id: `5e551111-3333-4333-8333-${String(nextSession).padStart(12, "0")}`,
        project_id: QA_PROJECT_ID,
        flag_id: body.flag_id ?? null,
        title: body.title ?? "新会话",
        created_at: "2026-10-25T09:00:00Z",
      });
      sessions.unshift(session);
      return HttpResponse.json(session, { status: 201 });
    }),

    http.get(messagePath, ({ params }) => {
      const sessionId = String(params.session_id);
      return HttpResponse.json(messages.filter((message) => message.session_id === sessionId));
    }),

    http.post(messagePath, async ({ request, params }) => {
      const sessionId = String(params.session_id);
      const body = (await request.json()) as Schemas["QaAsk"];
      options.onAsk?.(body, sessionId);

      if (options.askError) {
        return HttpResponse.json(options.askError.problem, { status: options.askError.status });
      }

      let reply: Schemas["QaMessage"][];
      if (options.askReply) {
        reply = options.askReply(body.question, sessionId, sessionId);
      } else {
        nextMessage += 1;
        reply = [
          makeMessage({
            id: `5e551111-4444-4444-8444-${String(nextMessage).padStart(12, "0")}`,
            session_id: sessionId,
            role: "user",
            content: body.question,
            citations: [],
            rewritten_query: null,
            linked_entities: [],
            dropped_sentences: 0,
            degraded_level: 0,
          }),
          makeMessage({ session_id: sessionId }),
        ];
      }
      messages.push(...reply);
      return HttpResponse.json(reply);
    }),
  ];

  if (options.ruleRun === null) {
    handlers.push(
      http.get(`${API}/projects/:project_id/rule-runs/latest`, () =>
        HttpResponse.json(makeProblem("RULE_RUN_NOT_FOUND", 404, "还没有规则运行"), { status: 404 }),
      ),
    );
  } else {
    const summary = options.ruleRun ?? makeRuleRun();
    handlers.push(http.get(`${API}/projects/:project_id/rule-runs/latest`, () => HttpResponse.json(summary)));
  }

  return handlers;
}
