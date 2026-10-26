import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";
import { server } from "@/test/msw/server";
import EvalPage from "./index";
import type { EvalPageProps } from "./index";
import {
  E1_RUN_ID,
  E2_RUN_ID,
  RUNNING_RUN_ID,
  evalRunDetailHandler,
  evalRunsHandler,
  evalSummaryHandler,
  evalTriggerHandler,
  makeEvalCase,
  makeEvalMetric,
  makeEvalProblem,
  makeEvalRun,
  makeEvalRunDetail,
  makeEvalSummary,
} from "./eval.msw";

function renderEvalPage(props: EvalPageProps = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <EvalPage {...props} />
    </QueryClientProvider>,
  );
}

describe("EvalPage", () => {
  test("AC1: SC cards show the latest values and each suite trend has its points", async () => {
    server.use(
      evalSummaryHandler(),
      evalRunsHandler([
        makeEvalRun({ id: E1_RUN_ID }),
        makeEvalRun({ id: E2_RUN_ID, suite: "E2", started_at: "2026-10-21T08:00:00Z" }),
      ]),
    );
    renderEvalPage();

    expect(await screen.findByTestId("sc-value-SC-1")).toHaveTextContent("0.78");
    expect(screen.getByTestId("sc-value-SC-2")).toHaveTextContent("0.96");
    expect(screen.getByTestId("sc-status-SC-1")).toHaveTextContent("达标");
    expect(screen.getByTestId("sc-status-SC-4")).toHaveTextContent("未达标");
    expect(screen.getByTestId("sc-card-SC-1")).toHaveTextContent("目标：0.70");

    const trendE1 = await screen.findByTestId("trend-E1");
    expect(within(trendE1).getAllByTestId(/^trend-point-E1-/)).toHaveLength(2);
    const trendE2 = screen.getByTestId("trend-E2");
    expect(within(trendE2).getAllByTestId(/^trend-point-E2-/)).toHaveLength(2);

    // One E1 run and one E2 run in the history table.
    expect(screen.getAllByTestId(/^eval-run-suite-/)).toHaveLength(2);
  });

  test("AC2: filtering a run to failed cases only shows passed=false with expected vs actual", async () => {
    const detail = makeEvalRunDetail();
    server.use(
      evalSummaryHandler(),
      evalRunsHandler([makeEvalRun({ id: E2_RUN_ID, suite: "E2" })]),
      evalRunDetailHandler(detail),
    );
    renderEvalPage();

    fireEvent.click(await screen.findByTestId(`eval-run-open-${E2_RUN_ID}`));

    expect(await screen.findByTestId("case-key-case-001")).toBeInTheDocument();
    expect(screen.getByTestId("case-passed-case-002")).toHaveTextContent("未通过");
    expect(screen.getByTestId("case-expected-case-002")).toHaveTextContent('"value":"35.00"');
    expect(screen.getByTestId("case-actual-case-002")).toHaveTextContent('"value":"30.00"');

    fireEvent.click(screen.getByRole("radio", { name: "仅失败例" }));

    await waitFor(() => expect(screen.queryByTestId("case-key-case-001")).toBeNull());
    expect(screen.getByTestId("case-key-case-002")).toBeInTheDocument();
    expect(screen.getByTestId("case-passed-case-002")).toHaveTextContent("未通过");
    expect(screen.getByTestId("case-expected-case-002")).toHaveTextContent("35.00");
    expect(screen.getByTestId("case-actual-case-002")).toHaveTextContent("30.00");
  });

  test("AC3: triggering a run prepends a running row and polls it to succeeded", async () => {
    const existing = makeEvalRun({ id: E2_RUN_ID, suite: "E2" });
    const running = makeEvalRun({
      id: RUNNING_RUN_ID,
      suite: "E1",
      dataset_version: "2026-10",
      status: "running",
      metrics: {},
      started_at: "2026-10-25T10:00:00Z",
      finished_at: null,
    });
    const succeeded = makeEvalRun({
      ...running,
      status: "succeeded",
      finished_at: "2026-10-25T10:05:00Z",
    });

    let phase: "initial" | "running" | "succeeded" = "initial";
    let posted: Schemas["EvalRunCreate"] | null = null;

    server.use(
      evalSummaryHandler(),
      http.get("/api/v1/eval/runs", () => {
        const items =
          phase === "initial" ? [existing] : phase === "running" ? [running, existing] : [succeeded, existing];
        return HttpResponse.json({ items, page: 1, size: 20, total: items.length });
      }),
      evalTriggerHandler((body) => {
        posted = body;
      }, running),
    );
    renderEvalPage({ pollIntervalMs: 25 });

    expect(await screen.findByTestId(`eval-run-suite-${E2_RUN_ID}`)).toHaveTextContent("E2");

    // The run is still running when the list first shows it; flip the backend
    // to "succeeded" only after we have observed the running row.
    phase = "running";
    fireEvent.change(screen.getByTestId("eval-suite-select"), { target: { value: "E1" } });
    fireEvent.change(screen.getByTestId("eval-dataset-version"), { target: { value: "2026-10" } });
    fireEvent.click(screen.getByTestId("eval-trigger-submit"));

    expect(await screen.findByTestId("eval-trigger-success")).toHaveTextContent("已提交评测 E1");
    await waitFor(() => expect(posted).toEqual({ suite: "E1", dataset_version: "2026-10" }));

    expect(await screen.findByTestId(`eval-run-status-${RUNNING_RUN_ID}`)).toHaveTextContent("运行中");
    expect(screen.getAllByTestId(/^eval-run-suite-/)[0]).toHaveTextContent("E1");

    phase = "succeeded";
    await waitFor(
      () =>
        expect(screen.getByTestId(`eval-run-status-${RUNNING_RUN_ID}`)).toHaveTextContent("成功"),
      { timeout: 4000 },
    );
    expect(screen.getAllByTestId(/^eval-run-suite-/)[0]).toHaveTextContent("E1");
  });

  test("AC4: EVAL_RUNNING shows ProblemAlert and does not submit again", async () => {
    let posts = 0;
    server.use(
      evalSummaryHandler(),
      evalRunsHandler([makeEvalRun({ id: E2_RUN_ID, suite: "E2" })]),
      http.post("/api/v1/eval/runs", () => {
        posts += 1;
        return HttpResponse.json(
          makeEvalProblem("EVAL_RUNNING", 409, "suite E1 已有运行中的评测"),
          { status: 409 },
        );
      }),
    );
    renderEvalPage();

    expect(await screen.findByTestId(`eval-run-suite-${E2_RUN_ID}`)).toBeInTheDocument();
    fireEvent.change(screen.getByTestId("eval-dataset-version"), { target: { value: "2026-10" } });
    fireEvent.click(screen.getByTestId("eval-trigger-submit"));

    const alert = await screen.findByTestId("problem-alert");
    expect(alert).toHaveTextContent("EVAL_RUNNING");
    expect(alert).toHaveTextContent("已有运行中的评测");
    expect(posts).toBe(1);
    expect(screen.queryByTestId("eval-trigger-success")).toBeNull();
    expect(screen.getAllByTestId(/^eval-run-suite-/)).toHaveLength(1);
  });

  test("edge: no eval data shows the empty message and the trigger entry", async () => {
    server.use(
      evalSummaryHandler(makeEvalSummary({ sc: [], suites: [] })),
      evalRunsHandler([]),
    );
    renderEvalPage();

    expect(await screen.findByTestId("eval-empty")).toHaveTextContent("还没有评测结果");
    expect(screen.getByTestId("eval-trigger-submit")).toBeInTheDocument();
    expect(await screen.findByTestId("eval-runs-empty")).toHaveTextContent("还没有评测结果");
  });

  test("edge: null metric values render — instead of 0", async () => {
    const detail = makeEvalRunDetail({
      id: E2_RUN_ID,
      suite: "E2",
      status: "succeeded",
      metrics: { f1: null, precision: "0.81" },
      cases: [makeEvalCase()],
    });
    server.use(
      evalSummaryHandler(
        makeEvalSummary({
          sc: [
            makeEvalMetric({
              key: "SC-3",
              label: "字段级 F1",
              value: null,
              target: "0.85",
              passed: false,
            }),
          ],
          suites: [],
        }),
      ),
      evalRunsHandler([makeEvalRun({ id: E2_RUN_ID, suite: "E2" })]),
      evalRunDetailHandler(detail),
    );
    renderEvalPage();

    const scValue = await screen.findByTestId("sc-value-SC-3");
    expect(scValue.textContent).toBe("—");
    expect(scValue).not.toHaveTextContent("0");

    fireEvent.click(screen.getByTestId(`eval-run-open-${E2_RUN_ID}`));
    const metricValue = await screen.findByTestId("eval-metric-value-f1");
    expect(metricValue.textContent).toBe("—");
    expect(metricValue).not.toHaveTextContent("0");
    expect(screen.getByTestId("eval-metric-value-precision")).toHaveTextContent("0.81");
  });

  test("edge: long case text is collapsed and can be expanded", async () => {
    const longText = "很长的抽取文本".repeat(20);
    const detail = makeEvalRunDetail({
      id: E2_RUN_ID,
      suite: "E2",
      cases: [
        makeEvalCase({
          case_key: "case-long",
          expected: { raw: longText },
          actual: { raw: "短文本" },
          passed: false,
        }),
      ],
    });
    server.use(
      evalSummaryHandler(),
      evalRunsHandler([makeEvalRun({ id: E2_RUN_ID, suite: "E2" })]),
      evalRunDetailHandler(detail),
    );
    renderEvalPage();

    fireEvent.click(await screen.findByTestId(`eval-run-open-${E2_RUN_ID}`));

    const expected = await screen.findByTestId("case-expected-case-long");
    const toggle = within(expected).getByTestId("case-expected-case-long-toggle");
    expect(toggle).toHaveTextContent("展开");
    expect(expected.textContent).toContain("…");
    expect(expected).not.toHaveTextContent(longText);

    fireEvent.click(toggle);

    expect(screen.getByTestId("case-expected-case-long")).toHaveTextContent(longText);
    expect(screen.getByTestId("case-expected-case-long-toggle")).toHaveTextContent("收起");
  });
});
