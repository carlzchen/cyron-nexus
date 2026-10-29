import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { Schemas } from "@/api/client";
import { server } from "@/test/msw/server";
import CandidatesPage from "./index";
import {
  CANDIDATE_PROJECT_ID,
  candidateListHandler,
  candidateReviewHandler,
  makeCandidate,
  makeCandidateReviewResult,
  makeProblem,
} from "./candidates.msw";

function renderCandidatesPage(projectId: string = CANDIDATE_PROJECT_ID) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/projects/${projectId}/candidates`]}>
        <Routes>
          <Route path="/projects/:id/candidates" element={<CandidatesPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("CandidatesPage", () => {
  test("loads all pages within the API limit", async () => {
    const items = Array.from({ length: 101 }, (_, i) => makeCandidate({ id: `candidate-${i}`, status: "pending", }));
    const requests: string[] = [];
    server.use(http.get("/api/v1/projects/:project_id/candidates", ({ request }) => {
      const params = new URL(request.url).searchParams;
      const page = Number(params.get("page"));
      const size = Number(params.get("size"));
      requests.push(`${params.get("status")}:${page}:${size}`);
      if (size > 100) return HttpResponse.json(makeProblem("VALIDATION_ERROR", 422, "size too large"), { status: 422 });
      return HttpResponse.json({ items: items.slice((page - 1) * size, page * size), page, size, total: items.length });
    }));
    renderCandidatesPage();
    expect(await screen.findByTestId("candidate-row-candidate-100")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "待处理" })); await waitFor(() => expect(requests).toContain("pending:2:100"));
    expect(requests).toContain("null:2:100");
  });

  test("reports later page failure without showing partial results", async () => {
    server.use(http.get("/api/v1/projects/:project_id/candidates", ({ request }) => {
      const page = Number(new URL(request.url).searchParams.get("page"));
      if (page === 2) return HttpResponse.json(makeProblem("VALIDATION_ERROR", 422, "分页失败"), { status: 422 });
      return HttpResponse.json({ items: Array.from({ length: 100 }, (_, i) => makeCandidate({ id: `candidate-${i}` })), page: 1, size: 100, total: 101 });
    }));
    renderCandidatesPage();
    expect(await screen.findByText(/分页失败/)).toBeInTheDocument();
    expect(screen.queryByTestId("candidate-row-candidate-0")).not.toBeInTheDocument();
  });

  test("lists candidates with kind, confidence, evidence and status", async () => {
    const candidate = makeCandidate();
    server.use(candidateListHandler([candidate]));
    renderCandidatesPage();

    const row = await screen.findByTestId(`candidate-row-${candidate.id}`);
    expect(row).toHaveTextContent("疑似同一人");
    expect(row).toHaveTextContent("张三");
    expect(row).toHaveTextContent("92%");
    expect(row).toHaveTextContent("同任职单位");
    expect(row).toHaveTextContent("同出生年份");
    expect(row).toHaveTextContent("待处理");
  });

  test("confirm sends the review body and shows the flag changes returned by the gateway", async () => {
    const user = userEvent.setup();
    const candidate = makeCandidate();
    let posted: Schemas["CandidateReviewCreate"] | null = null;

    server.use(
      candidateListHandler([candidate]),
      candidateReviewHandler((body) => {
        posted = body;
      }),
    );
    renderCandidatesPage();

    await user.click(await screen.findByTestId(`candidate-row-${candidate.id}`));
    await user.type(await screen.findByTestId("candidate-review-reason"), "确认同一人");
    await user.click(screen.getByTestId("candidate-review-submit"));

    const result = await screen.findByTestId("candidate-review-result");
    expect(result).toHaveTextContent("核查提示新增 2 条");
    expect(result).toHaveTextContent("撤销 1 条");
    expect(posted).toEqual({ decision: "confirm", reason: "确认同一人" });
  });

  test("dismiss requires a reason and submits the chosen decision", async () => {
    const candidate = makeCandidate();
    let posted: Schemas["CandidateReviewCreate"] | null = null;

    server.use(
      candidateListHandler([candidate]),
      candidateReviewHandler((body) => {
        posted = body;
      }),
    );
    renderCandidatesPage();

    fireEvent.click(await screen.findByTestId(`candidate-row-${candidate.id}`));
    fireEvent.click(await screen.findByRole("radio", { name: "驳回" }));
    fireEvent.click(screen.getByTestId("candidate-review-submit"));

    expect(await screen.findByTestId("candidate-review-validation")).toHaveTextContent(
      "请填写复核意见",
    );
    expect(posted).toBeNull();

    fireEvent.change(screen.getByTestId("candidate-review-reason"), {
      target: { value: "非同一人，任职单位不同" },
    });
    fireEvent.click(screen.getByTestId("candidate-review-submit"));

    expect(await screen.findByTestId("candidate-review-result")).toBeInTheDocument();
    expect(posted).toEqual({ decision: "dismiss", reason: "非同一人，任职单位不同" });
  });

  test("status filter requests only the selected status", async () => {
    const pending = makeCandidate({ id: "c1111111-1111-4111-8111-111111111111", status: "pending" });
    const confirmed = makeCandidate({ id: "c2222222-2222-4222-8222-222222222222", status: "confirmed" });
    const statuses: (string | null)[] = [];

    server.use(
      http.get("/api/v1/projects/:project_id/candidates", ({ request }) => {
        const status = new URL(request.url).searchParams.get("status");
        statuses.push(status);
        const items = status === null ? [pending, confirmed] : [pending, confirmed].filter((item) => item.status === status);
        return HttpResponse.json({ items, page: 1, size: 200, total: items.length });
      }),
    );
    renderCandidatesPage();

    expect(await screen.findByTestId(`candidate-row-${pending.id}`)).toBeInTheDocument();
    expect(screen.getByTestId(`candidate-row-${confirmed.id}`)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("radio", { name: "待处理" }));

    await waitFor(() => expect(statuses).toContain("pending"));
    await waitFor(() =>
      expect(screen.queryByTestId(`candidate-row-${confirmed.id}`)).not.toBeInTheDocument(),
    );
    expect(screen.getByTestId(`candidate-row-${pending.id}`)).toBeInTheDocument();
  });

  test("edge case: RULES_RERUNNING is shown as a friendly message", async () => {
    const user = userEvent.setup();
    const candidate = makeCandidate();

    server.use(
      candidateListHandler([candidate]),
      http.post("/api/v1/projects/:project_id/candidates/:candidate_id/reviews", () =>
        HttpResponse.json(makeProblem("RULES_RERUNNING", 409, "规则正在重跑"), { status: 409 }),
      ),
    );
    renderCandidatesPage();

    await user.click(await screen.findByTestId(`candidate-row-${candidate.id}`));
    await user.type(await screen.findByTestId("candidate-review-reason"), "确认同一人");
    await user.click(screen.getByTestId("candidate-review-submit"));

    const alert = await screen.findByTestId("candidate-rules-rerunning");
    expect(alert).toHaveTextContent("规则重跑中，请稍后");
  });

  test("empty response renders the empty state", async () => {
    server.use(candidateListHandler([], 0));
    renderCandidatesPage();

    expect(await screen.findByTestId("candidates-empty")).toBeInTheDocument();
  });

  test("a result without flag changes is still shown", async () => {
    const user = userEvent.setup();
    const candidate = makeCandidate();
    server.use(
      candidateListHandler([candidate]),
      candidateReviewHandler(
        () => undefined,
        makeCandidateReviewResult({ flags_created: 0, flags_retired: 0 }),
      ),
    );
    renderCandidatesPage();

    await user.click(await screen.findByTestId(`candidate-row-${candidate.id}`));
    await user.type(await screen.findByTestId("candidate-review-reason"), "仅备注");
    await user.click(screen.getByRole("radio", { name: "备注" }));
    await user.click(screen.getByTestId("candidate-review-submit"));

    expect(await screen.findByTestId("candidate-review-result")).toHaveTextContent(
      "核查提示新增 0 条，撤销 0 条",
    );
  });
});
