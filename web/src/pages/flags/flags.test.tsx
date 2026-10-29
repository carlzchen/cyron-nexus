import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { Schemas } from "@/api/client";
import { server } from "@/test/msw/server";
import FlagsPage from "./index";
import {
  FLAG_PROJECT_ID,
  flagDetailHandler,
  flagListHandler,
  flagReviewHandler,
  makeFlag,
  makeFlagDetail,
  makeProblem,
  makeRuleRun,
  ruleRunHandler,
} from "./flags.msw";

function renderFlagsPage(projectId: string = FLAG_PROJECT_ID) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/projects/${projectId}/flags`]}>
        <Routes>
          <Route path="/projects/:id/flags" element={<FlagsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const PATH_STEPS: Schemas["PathStep"][] = [
  {
    edge_key: "1".repeat(64),
    rel_type: "HOLDS",
    src: "e1111111-1111-4111-8111-111111111111",
    dst: "e2222222-2222-4222-8222-222222222222",
    src_ref: { id: "e1111111-1111-4111-8111-111111111111", kind: "person", name: "甲" },
    dst_ref: { id: "e2222222-2222-4222-8222-222222222222", kind: "company", name: "乙" },
    provider: "document",
    fact_ids: [],
    props: { ratio: "0.35" },
  },
  {
    edge_key: "2".repeat(64),
    rel_type: "DIRECTOR_OF",
    src: "e2222222-2222-4222-8222-222222222222",
    dst: "e3333333-3333-4333-8333-333333333333",
    src_ref: { id: "e2222222-2222-4222-8222-222222222222", kind: "company", name: "乙" },
    dst_ref: { id: "e3333333-3333-4333-8333-333333333333", kind: "company", name: "丙" },
    provider: "document",
    fact_ids: [],
    props: {},
  },
];

describe("FlagsPage", () => {
  test("loads all pages within the API limit", async () => {
    const items = Array.from({ length: 101 }, (_, i) => makeFlag({ id: `flag-${i}`, outcome: "data_insufficient", subject: null, object: null, }));
    const requests: string[] = [];
    server.use(http.get("/api/v1/projects/:project_id/flags", ({ request }) => {
      const params = new URL(request.url).searchParams;
      const page = Number(params.get("page"));
      const size = Number(params.get("size"));
      requests.push(`${params.get("status")}:${page}:${size}`);
      if (size > 100) return HttpResponse.json(makeProblem("VALIDATION_ERROR", 422, "size too large"), { status: 422 });
      return HttpResponse.json({ items: items.slice((page - 1) * size, page * size), page, size, total: items.length });
    }));
    renderFlagsPage();
    expect(await screen.findByTestId("flag-row-flag-100")).toBeInTheDocument();
    expect(screen.getByTestId("batch-acknowledge")).toHaveTextContent("101");
    expect(requests).toContain("null:2:100");
  });

  test("reports later page failure without showing partial results", async () => {
    server.use(http.get("/api/v1/projects/:project_id/flags", ({ request }) => {
      const page = Number(new URL(request.url).searchParams.get("page"));
      if (page === 2) return HttpResponse.json(makeProblem("VALIDATION_ERROR", 422, "分页失败"), { status: 422 });
      return HttpResponse.json({ items: Array.from({ length: 100 }, (_, i) => makeFlag({ id: `flag-${i}` })), page: 1, size: 100, total: 101 });
    }));
    renderFlagsPage();
    expect(await screen.findByText(/分页失败/)).toBeInTheDocument();
    expect(screen.queryByTestId("flags-hit-group")).not.toBeInTheDocument();
  });

  test("AC1: groups hits and data_insufficient; data_insufficient never enters severity ordering", async () => {
    const medium = makeFlag({
      id: "f2111111-1111-4111-8111-111111111111",
      rule_id: "CN-02",
      title: "弱关系路径命中",
      severity: "medium",
      created_at: "2026-10-24T08:00:00Z",
    });
    const high = makeFlag({
      id: "f1111111-1111-4111-8111-111111111111",
      rule_id: "CN-01",
      title: "强关系路径命中",
      severity: "high",
      created_at: "2026-10-25T08:00:00Z",
    });
    // Deliberately give the data_insufficient flag a high severity: it must
    // still be excluded from the hit severity ordering and shown on its own.
    const insufficient = makeFlag({
      id: "f3111111-1111-4111-8111-111111111111",
      rule_id: "CN-04",
      title: "客户同时为供应商",
      severity: "high",
      outcome: "data_insufficient",
      subject: null,
      object: null,
      missing_requirements: ["counterparty_side_data"],
    });

    server.use(flagListHandler([medium, insufficient, high]));
    renderFlagsPage();

    const hitGroup = await screen.findByTestId("flags-hit-group");
    const hitRows = within(hitGroup).getAllByTestId(/^flag-row-/);
    expect(hitRows).toHaveLength(2);
    expect(hitRows[0]).toHaveTextContent("CN-01");
    expect(hitRows[1]).toHaveTextContent("CN-02");
    expect(within(hitGroup).queryByTestId(`flag-row-${insufficient.id}`)).toBeNull();

    const insufficientGroup = screen.getByTestId("flags-insufficient-group");
    expect(within(insufficientGroup).getByTestId(`flag-row-${insufficient.id}`)).toBeInTheDocument();
    expect(screen.getAllByTestId(`flag-row-${insufficient.id}`)).toHaveLength(1);
  });

  test("AC2: zero flags still shows every rule's coverage as targets_with_data/targets", async () => {
    server.use(flagListHandler([], 0), ruleRunHandler(makeRuleRun()));
    renderFlagsPage();

    expect(await screen.findByTestId("flags-empty")).toBeInTheDocument();
    expect(await screen.findByTestId("coverage-CN-01")).toHaveTextContent("3/5");
    expect(screen.getByTestId("coverage-CN-04")).toHaveTextContent("0/2");
    expect(screen.getByTestId("coverage-table")).toHaveTextContent("规则覆盖率");
    expect(screen.getByTestId("flags-coverage")).toHaveTextContent("cn_ipo");
  });

  test("AC4: flag detail renders the path as chained text", async () => {
    const user = userEvent.setup();
    const flag = makeFlag({ id: "f4111111-1111-4111-8111-111111111111" });
    const detail = makeFlagDetail({
      id: flag.id,
      rule_id: flag.rule_id,
      title: flag.title,
      path: PATH_STEPS,
      paths_count: 1,
    });

    server.use(flagListHandler([flag]), flagDetailHandler(detail));
    renderFlagsPage();

    await user.click(await screen.findByTestId(`flag-row-${flag.id}`));

    const path = await screen.findByTestId("flag-path");
    expect(path.textContent).toBe("甲 —持股 35%→ 乙 —董事→ 丙");
  });

  test("AC3: dismissing requires a dismiss_category before the review is submitted", async () => {
    const flag = makeFlag({ id: "f5111111-1111-4111-8111-111111111111" });
    const detail = makeFlagDetail({ id: flag.id, rule_id: flag.rule_id, title: flag.title });
    let posted: Schemas["FlagReviewCreate"] | null = null;

    server.use(
      flagListHandler([flag]),
      flagDetailHandler(detail),
      flagReviewHandler((body) => {
        posted = body;
      }),
    );
    renderFlagsPage();

    fireEvent.click(await screen.findByTestId(`flag-row-${flag.id}`));
    fireEvent.click(await screen.findByRole("radio", { name: "驳回" }));
    fireEvent.change(screen.getByTestId("review-reason"), { target: { value: "已在招股书中披露" } });
    fireEvent.click(screen.getByTestId("review-submit"));

    expect(await screen.findByTestId("review-validation")).toHaveTextContent("驳回必须选择驳回原因");
    expect(posted).toBeNull();

    fireEvent.change(screen.getByTestId("dismiss-category"), {
      target: { value: "already_disclosed" },
    });
    fireEvent.click(screen.getByTestId("review-submit"));

    expect(await screen.findByTestId("review-success")).toBeInTheDocument();
    expect(posted).toEqual({
      decision: "dismiss",
      reason: "已在招股书中披露",
      dismiss_category: "already_disclosed",
    });
  });

  test("edge case: RULES_RERUNNING is shown as a friendly message", async () => {
    const user = userEvent.setup();
    const flag = makeFlag({ id: "f6111111-1111-4111-8111-111111111111" });
    const detail = makeFlagDetail({ id: flag.id, rule_id: flag.rule_id, title: flag.title });

    server.use(
      flagListHandler([flag]),
      flagDetailHandler(detail),
      http.post("/api/v1/projects/:project_id/flags/:flag_id/reviews", () =>
        HttpResponse.json(makeProblem("RULES_RERUNNING", 409, "规则正在重跑"), { status: 409 }),
      ),
    );
    renderFlagsPage();

    await user.click(await screen.findByTestId(`flag-row-${flag.id}`));
    await user.type(await screen.findByTestId("review-reason"), "确认关联");
    await user.click(screen.getByTestId("review-submit"));

    const alert = await screen.findByTestId("flag-review-rules-rerunning");
    expect(alert).toHaveTextContent("规则重跑中，请稍后");
  });

  test("edge case: batch acknowledge only acknowledges open data_insufficient flags", async () => {
    const user = userEvent.setup();
    const openFlag = makeFlag({
      id: "f7111111-1111-4111-8111-111111111111",
      rule_id: "CN-04",
      title: "客户同时为供应商",
      outcome: "data_insufficient",
      severity: "info",
      subject: null,
      object: null,
      review_status: "open",
      missing_requirements: ["counterparty_side_data"],
    });
    const alreadyAcknowledged = makeFlag({
      id: "f8111111-1111-4111-8111-111111111111",
      rule_id: "CN-08",
      title: "一致行动人数据不足",
      outcome: "data_insufficient",
      severity: "info",
      subject: null,
      object: null,
      review_status: "confirmed",
      missing_requirements: ["concert_party"],
    });
    const bodies: Schemas["FlagReviewCreate"][] = [];
    const reviewedIds: string[] = [];

    server.use(
      flagListHandler([openFlag, alreadyAcknowledged]),
      http.post("/api/v1/projects/:project_id/flags/:flag_id/reviews", async ({ request, params }) => {
        reviewedIds.push(String(params.flag_id));
        bodies.push((await request.json()) as Schemas["FlagReviewCreate"]);
        return HttpResponse.json({}, { status: 201 });
      }),
    );
    renderFlagsPage();

    await user.click(await screen.findByTestId("batch-acknowledge"));

    expect(await screen.findByTestId("batch-acknowledge-success")).toHaveTextContent(
      "已确认 1 条数据不足提示",
    );
    expect(reviewedIds).toEqual([openFlag.id]);
    expect(bodies).toHaveLength(1);
    expect(bodies[0].decision).toBe("acknowledge");
    expect(bodies[0].reason).not.toBe("");
    expect(bodies[0]).not.toHaveProperty("dismiss_category");
  });

  test("edge case: a partial batch acknowledge reports counts plus code and still refreshes", async () => {
    const user = userEvent.setup();
    const first = makeFlag({
      id: "f9111111-1111-4111-8111-111111111111",
      rule_id: "CN-04",
      title: "客户同时为供应商",
      outcome: "data_insufficient",
      severity: "info",
      subject: null,
      object: null,
      review_status: "open",
      missing_requirements: ["counterparty_side_data"],
    });
    const second = makeFlag({
      id: "fa111111-1111-4111-8111-111111111111",
      rule_id: "CN-08",
      title: "一致行动人数据不足",
      outcome: "data_insufficient",
      severity: "info",
      subject: null,
      object: null,
      review_status: "open",
      missing_requirements: ["concert_party"],
    });
    let listCalls = 0;
    const attempts: string[] = [];

    server.use(
      http.get("/api/v1/projects/:project_id/flags", ({ request }) => {
        listCalls += 1;
        const outcome = new URL(request.url).searchParams.get("outcome");
        const items = [first, second].filter((flag) => outcome === null || flag.outcome === outcome);
        return HttpResponse.json({ items, page: 1, size: 200, total: items.length });
      }),
      http.post("/api/v1/projects/:project_id/flags/:flag_id/reviews", ({ params }) => {
        attempts.push(String(params.flag_id));
        if (attempts.length === 2) {
          return HttpResponse.json(makeProblem("RULES_RERUNNING", 409, "规则正在重跑"), { status: 409 });
        }
        return HttpResponse.json({}, { status: 201 });
      }),
    );
    renderFlagsPage();

    await user.click(await screen.findByTestId("batch-acknowledge"));

    const errorBox = await screen.findByTestId("batch-acknowledge-error");
    expect(within(errorBox).getByTestId("problem-code")).toHaveTextContent("RULES_RERUNNING");
    expect(within(errorBox).getByTestId("problem-detail")).toHaveTextContent("已确认 1 条，1 条失败");
    expect(within(errorBox).getByText("规则重跑中，请稍后")).toBeInTheDocument();
    expect(attempts).toEqual([first.id, second.id]);
    await waitFor(() => expect(listCalls).toBeGreaterThanOrEqual(2));
  });
});
