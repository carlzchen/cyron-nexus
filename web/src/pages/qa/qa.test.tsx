import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation, useParams } from "react-router-dom";
import type { Schemas } from "@/api/client";
import { server } from "@/test/msw/server";
import QaPage, { NO_EVIDENCE_ANSWER, groupCitationBadges, splitSentences, suggestedQuestions } from "./index";
import {
  QA_DOCUMENT_ID,
  QA_FLAG_ID,
  QA_PROJECT_ID,
  makeCitation,
  makeMessage,
  makeProblem,
  makeRuleRun,
  makeSession,
  qaHandlers,
} from "./qa.msw";

function renderQaPage(search = "") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/projects/${QA_PROJECT_ID}/qa${search}`]}>
        <Routes>
          <Route path="/projects/:id/qa" element={<QaPage />} />
          <Route path="/projects/:id/documents/:doc/page/:page" element={<DocumentPageProbe />} />
          <Route path="/projects/:id/graph" element={<GraphPageProbe />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function DocumentPageProbe() {
  const { id, doc, page } = useParams<{ id: string; doc: string; page: string }>();
  return <div data-testid="document-page-probe">{`${id}/${doc}/${page}`}</div>;
}

function GraphPageProbe() {
  const { id } = useParams<{ id: string }>();
  const location = useLocation();
  return <div data-testid="graph-page-probe">{`${id}${location.search}`}</div>;
}

const USER_MESSAGE_ID = "5e551111-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const ASSISTANT_MESSAGE_ID = "5e551111-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

function conversationMessages(answer: Partial<Schemas["QaMessage"]> = {}): Schemas["QaMessage"][] {
  return [
    makeMessage({
      id: USER_MESSAGE_ID,
      role: "user",
      content: "这家客户和发行人是什么关系？",
      rewritten_query: null,
      linked_entities: [],
      citations: [],
      dropped_sentences: 0,
      degraded_level: 0,
    }),
    makeMessage({ id: ASSISTANT_MESSAGE_ID, ...answer }),
  ];
}

describe("QaPage", () => {
  test("AC1 test_answer_with_citations: asking shows the answer, citation list and navigates to the page", async () => {
    const user = userEvent.setup();
    const assistant = makeMessage({
      id: ASSISTANT_MESSAGE_ID,
      rewritten_query: "客户丙与发行人是什么关系？",
      linked_entities: [{ id: "e3333333-3333-4333-8333-333333333333", kind: "company", name: "客户丙" }],
      citations: [
        makeCitation(),
        makeCitation({
          page_start: 31,
          page_end: 31,
          quote: "客户丙与发行人的交易金额为 1,200 万元。",
        }),
      ],
    });

    server.use(
      ...qaHandlers({
        sessions: [makeSession()],
        messages: [],
        askReply: () => conversationMessages(assistant),
      }),
    );
    renderQaPage();

    await user.type(await screen.findByTestId("qa-question-input"), "这家客户和发行人是什么关系？");
    await user.click(screen.getByTestId("qa-ask-submit"));

    const citations = await screen.findByTestId("qa-citations");
    expect(citations).toHaveTextContent("招股说明书（注册稿）");
    expect(citations).toHaveTextContent("第 12 页");
    expect(citations).toHaveTextContent("第 31 页");
    expect(screen.getAllByTestId(/^qa-citation-badge-/)).toHaveLength(2);

    // The rewritten question is folded away and can be expanded.
    await user.click(screen.getByText("改写后的问题"));
    expect(await screen.findByTestId("qa-rewritten-text")).toHaveTextContent("客户丙与发行人是什么关系？");

    const entity = screen.getByTestId("qa-entity-e3333333-3333-4333-8333-333333333333");
    expect(entity).toHaveAttribute("href", `/projects/${QA_PROJECT_ID}/graph?entity_id=e3333333-3333-4333-8333-333333333333`);

    await user.click(screen.getByTestId("qa-citation-0"));
    expect(await screen.findByTestId("document-page-probe")).toHaveTextContent(
      `${QA_PROJECT_ID}/${QA_DOCUMENT_ID}/12`,
    );
  });

  test("AC2 test_dropped_sentences_notice: dropped sentences produce a warning with the count", async () => {
    server.use(
      ...qaHandlers({
        sessions: [makeSession()],
        messages: conversationMessages({ dropped_sentences: 2 }),
      }),
    );
    renderQaPage();

    const notice = await screen.findByTestId("qa-dropped");
    expect(notice).toHaveTextContent("2 句未通过引用校验");
    expect(notice).toHaveTextContent("未显示");
  });

  test("AC3 test_no_evidence_neutral: no-evidence answer is neutral, not a red error", async () => {
    server.use(
      ...qaHandlers({
        sessions: [makeSession()],
        messages: conversationMessages({
          content: NO_EVIDENCE_ANSWER,
          citations: [],
          dropped_sentences: 0,
        }),
      }),
    );
    renderQaPage();

    const neutral = await screen.findByTestId("qa-no-evidence");
    expect(neutral).toHaveTextContent("在本项目资料中未找到依据");
    expect(neutral).toHaveTextContent("换个问法");
    expect(neutral.className).not.toContain("ant-alert-error");
    expect(screen.queryByTestId("problem-alert")).toBeNull();
  });

  test("AC4 test_l1_badge: L1 degradation badge renders above the answer", async () => {
    server.use(
      ...qaHandlers({
        sessions: [makeSession()],
        messages: conversationMessages({ degraded_level: 1 }),
      }),
    );
    renderQaPage();

    const badge = await screen.findByTestId("degrade-badge");
    expect(badge).toHaveTextContent("L1");
    expect(screen.getByTestId("qa-degrade")).toHaveTextContent("reranker");

    const answer = screen.getByTestId("qa-answer-content");
    expect(badge.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  test("edge case: an answer longer than 5000 characters stays readable in a scroll container", async () => {
    const longAnswer = `${"甲".repeat(2600)}。${"乙".repeat(2600)}。`;
    expect(longAnswer.length).toBeGreaterThan(5000);
    server.use(
      ...qaHandlers({
        sessions: [makeSession()],
        messages: conversationMessages({ content: longAnswer, citations: [] }),
      }),
    );
    renderQaPage();

    const answer = await screen.findByTestId("qa-answer-content");
    expect(answer.textContent).toContain("乙".repeat(2600));
    expect(answer.style.overflowY).toBe("auto");
    expect(answer.style.maxHeight).not.toBe("");
  });

  test("edge case: 503 LOCAL_MODEL_UNAVAILABLE explains private documents need the local model", async () => {
    const user = userEvent.setup();
    server.use(
      ...qaHandlers({
        sessions: [makeSession()],
        messages: [],
        askError: {
          status: 503,
          problem: makeProblem("LOCAL_MODEL_UNAVAILABLE", 503, "本地模型不可用"),
        },
      }),
    );
    renderQaPage();

    await user.type(await screen.findByTestId("qa-question-input"), "客户和发行人是什么关系？");
    await user.click(screen.getByTestId("qa-ask-submit"));

    const alert = await screen.findByTestId("qa-local-model-unavailable");
    expect(alert).toHaveTextContent("私有资料");
    expect(alert).toHaveTextContent("本地模型");
  });

  test("edge case: an empty conversation shows questions derived from rule coverage", async () => {
    server.use(...qaHandlers({ sessions: [], messages: [], ruleRun: makeRuleRun() }));
    renderQaPage();

    expect(await screen.findByTestId("qa-recommendations")).toBeInTheDocument();
    const suggestions = await screen.findAllByTestId("qa-suggestion");
    expect(suggestions.length).toBeGreaterThan(0);
    expect(suggestions[0]).toHaveTextContent("客户供应商强关系");
    expect(screen.queryByTestId("qa-answer-content")).toBeNull();
  });

  test("edge case: with no rule run yet the empty conversation still offers fallback questions", async () => {
    server.use(...qaHandlers({ sessions: [], messages: [], ruleRun: null }));
    renderQaPage();

    const suggestions = await screen.findAllByTestId("qa-suggestion");
    expect(suggestions.length).toBeGreaterThan(0);
    expect(screen.getByTestId("qa-recommendations")).toHaveTextContent("推荐问题");
  });

  test("a flag_id from the flag detail is carried into the new session", async () => {
    const user = userEvent.setup();
    let created: Schemas["QaSessionCreate"] | null = null;
    server.use(
      ...qaHandlers({
        sessions: [],
        messages: [],
        onCreateSession: (body) => {
          created = body;
        },
      }),
    );
    renderQaPage(`?flag_id=${QA_FLAG_ID}`);

    expect(await screen.findByTestId("qa-flag-context")).toHaveTextContent("关联核查提示");
    const suggestion = (await screen.findAllByTestId("qa-suggestion"))[0];
    await user.click(suggestion);

    await waitFor(() => expect(created).not.toBeNull());
    expect((created as Schemas["QaSessionCreate"] | null)?.flag_id).toBe(QA_FLAG_ID);
  });

  test("pure helpers: split sentences, attach citation badges and derive suggestions", () => {
    const sentences = splitSentences("甲持有乙 30% 的股权。丙是甲的董事！");
    expect(sentences).toEqual(["甲持有乙 30% 的股权。", "丙是甲的董事！"]);

    const badges = groupCitationBadges(sentences, [
      makeCitation({ quote: "甲持有乙 30% 的股权。" }),
      makeCitation({ quote: "丙是甲的董事！", page_start: 3, page_end: 3 }),
    ]);
    expect(badges).toEqual([[0], [1]]);

    const suggestions = suggestedQuestions(
      makeRuleRun({
        coverage: [
          {
            rule_id: "CN-01",
            title: "客户供应商强关系",
            targets: 5,
            targets_with_data: 3,
            hits: 1,
            data_insufficient: 0,
            layers: {},
          },
        ],
      }),
    );
    expect(suggestions[0]).toContain("客户供应商强关系");
  });

  test("selecting an existing session loads its messages", async () => {
    const user = userEvent.setup();
    const second = makeSession({
      id: "5e551111-cccc-4ccc-8ccc-cccccccccccc",
      title: "第二个会话",
    });
    server.use(
      ...qaHandlers({
        sessions: [makeSession(), second],
        messages: [
          ...conversationMessages({ citations: [] }),
          makeMessage({
            id: "5e551111-dddd-4ddd-8ddd-dddddddddddd",
            session_id: second.id,
            role: "assistant",
            content: "第二个会话的回答。",
            citations: [],
          }),
        ],
      }),
    );
    renderQaPage();

    await user.click(await screen.findByTestId(`qa-session-${second.id}`));
    expect(await screen.findByTestId("qa-answer-content")).toHaveTextContent("第二个会话的回答。");
  });
});
