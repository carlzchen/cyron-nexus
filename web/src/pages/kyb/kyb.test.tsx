import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { auth, type Schemas } from "@/api/client";
import { server } from "@/test/msw/server";
import KybPage from "./index";
import {
  KYB_PROJECT_ID,
  KYB_VALID_USCC,
  createKybConflictHandler,
  createKybHandler,
  makeProject,
  makeUboComputation,
  makeUboPage,
  makeUboResult,
  recomputeHandler,
  uboPageHandler,
} from "./kyb.msw";

const projectDetail = (overrides: Partial<Schemas["Project"]> = {}) => ({
  ...makeProject({ status: "reviewing", ...overrides }),
  counts: { documents: 0, documents_parsed: 0, documents_extracted: 0, flags_unacknowledged: 0,
    facts: 0, flags_open: 0, flags_total: 0, candidates_pending: 0, tasks_failed: 0 },
});

beforeEach(() => {
  server.use(http.get("/api/v1/projects/:project_id", () => HttpResponse.json(projectDetail())));
});

function renderKybPage(path: string = `/kyb/${KYB_PROJECT_ID}`) {
  auth.set("test-token");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/kyb" element={<KybPage />} />
          <Route path="/kyb/:id" element={<KybPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function fillCreateForm(uscc: string) {
  const user = userEvent.setup({ delay: null });
  await user.click(await screen.findByText("项目组一"));
  await user.type(screen.getByTestId("kyb-uscc"), uscc);
  return user;
}

describe("KybPage", () => {
  test("new private evidence shows that graph and rules need review", async () => {
    server.use(
      http.get("/api/v1/projects/:project_id", () => HttpResponse.json(projectDetail({
        status: "reviewing", status_reason: "私有资料已更新，需重新核对规则和关系图", completeness: "incomplete",
      }))),
      uboPageHandler(makeUboPage([], { incomplete: true })),
    );
    renderKybPage();
    expect(await screen.findByTestId("kyb-private-pending")).toHaveTextContent("需重新核对规则和关系图");
    expect(screen.getByTestId("kyb-recompute")).toBeDisabled();
  });
  test("running project hides stale results and disables recompute", async () => {
    server.use(
      http.get("/api/v1/projects/:project_id", () => HttpResponse.json(projectDetail({ status: "enriching" }))),
      uboPageHandler(makeUboPage([makeUboResult()])),
    );
    renderKybPage();
    expect(await screen.findByTestId("kyb-processing")).toHaveTextContent("正在查询工商资料");
    expect(screen.queryByTestId("kyb-owner-table")).not.toBeInTheDocument();
    expect(screen.getByTestId("kyb-recompute")).toBeDisabled();
  });

  test("unconfirmed dispatch offers safe retry", async () => {
    let calls = 0;
    server.use(
      http.get("/api/v1/projects/:project_id", () => HttpResponse.json(projectDetail({
        status: "created", status_reason: "任务启动状态未确认", current_run_no: 0,
      }))),
      http.post("/api/v1/projects/:project_id/runs", () => {
        calls += 1;
        return HttpResponse.json({ project_id: KYB_PROJECT_ID, run_no: 1, status: "created" }, { status: 202 });
      }),
      uboPageHandler(makeUboPage([])),
    );
    renderKybPage();
    const retry = await screen.findByTestId("kyb-retry");
    expect(retry).toHaveTextContent("任务启动状态未确认");
    await userEvent.click(within(retry).getByRole("button", { name: "重新启动" }));
    await waitFor(() => expect(calls).toBe(1));
  });
  test("a saved circular ownership result remains marked approximate after reload", async () => {
    server.use(uboPageHandler(makeUboPage([makeUboResult()], { cycles_truncated: true, incomplete: true })));
    renderKybPage();
    expect(await screen.findByTestId("kyb-cycles")).toHaveTextContent("存在交叉持股，比例为近似值");
  });

  test("test_owner_table_sorted", async () => {
    // AC1: 2 owners at/above 25% plus 1 concert party; descending by ratio and
    // the control column uses Chinese copy, not the enum wire values.
    const zhang = makeUboResult({
      id: "b1111111-1111-4111-8111-111111111111",
      person_name: "张三",
      ratio: "0.4",
      control_type: "equity_25",
    });
    const li = makeUboResult({
      id: "b2111111-1111-4111-8111-111111111111",
      person_name: "李四",
      ratio: "0.25",
      control_type: "equity_25",
    });
    const wang = makeUboResult({
      id: "b3111111-1111-4111-8111-111111111111",
      person_name: "王五",
      ratio: "0.18",
      control_type: "concert_action",
    });

    server.use(uboPageHandler(makeUboPage([wang, li, zhang])));
    renderKybPage();

    const rows = await screen.findAllByTestId(/^kyb-row-/);
    expect(rows).toHaveLength(3);

    expect(rows[0]).toHaveTextContent("张三");
    expect(rows[0]).toHaveTextContent("间接持股 ≥25%");
    expect(within(rows[0]).getByTestId(`kyb-ratio-${zhang.id}`)).toHaveTextContent("40%");

    expect(rows[1]).toHaveTextContent("李四");
    expect(rows[1]).toHaveTextContent("间接持股 ≥25%");

    expect(rows[2]).toHaveTextContent("王五");
    expect(rows[2]).toHaveTextContent("一致行动");
    expect(within(rows[2]).getByTestId(`kyb-ratio-${wang.id}`)).toHaveTextContent("18%");
  });

  test("test_incomplete_banner", async () => {
    // AC2: banner + missing layers are shown, and already computed rows stay.
    const incompleteOwner = makeUboResult({
      id: "b4111111-1111-4111-8111-111111111111",
      person_name: "张三",
      ratio: "0.3",
      incomplete: true,
      missing_note: "第 3 层股东数据缺失：深圳市某某投资有限公司",
    });
    const completeOwner = makeUboResult({
      id: "b5111111-1111-4111-8111-111111111111",
      person_name: "李四",
      ratio: "0.2",
    });

    server.use(uboPageHandler(makeUboPage([incompleteOwner, completeOwner], { incomplete: true })));
    renderKybPage();

    const banner = await screen.findByTestId("kyb-incomplete");
    expect(banner).toHaveTextContent("股权链中断，结论不完整");
    expect(within(banner).getByTestId("kyb-missing-layers")).toHaveTextContent(
      "第 3 层股东数据缺失：深圳市某某投资有限公司",
    );

    const rows = await screen.findAllByTestId(/^kyb-row-/);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("张三");
    expect(rows[1]).toHaveTextContent("李四");
  });

  test("test_fallback_flagged", async () => {
    // AC3: fallback senior management has no person entity, so it is marked as
    // pending customer-provided ID data and never rendered as an empty link.
    const fallback = makeUboResult({
      id: "b6111111-1111-4111-8111-111111111111",
      person_name: "李四",
      person_entity_id: null,
      ratio: "0.1",
      control_type: "senior_management_fallback",
      path: [],
      missing_note: null,
    });
    const linked = makeUboResult({
      id: "b7111111-1111-4111-8111-111111111111",
      person_name: "张三",
      ratio: "0.5",
    });

    server.use(uboPageHandler(makeUboPage([linked, fallback])));
    renderKybPage();

    const fallbackRow = await screen.findByTestId(`kyb-row-${fallback.id}`);
    expect(fallbackRow).toHaveTextContent("李四");
    expect(fallbackRow).toHaveTextContent("高管兜底");
    expect(within(fallbackRow).getByTestId(`kyb-pending-id-${fallback.id}`)).toHaveTextContent(
      "待客户提供证件信息",
    );
    expect(within(fallbackRow).queryAllByRole("link")).toHaveLength(0);

    const linkedRow = screen.getByTestId(`kyb-row-${linked.id}`);
    expect(within(linkedRow).getByTestId(`kyb-person-link-${linked.id}`)).toBeInTheDocument();
  });

  test("test_invalid_uscc_blocked", async () => {
    // AC4: an invalid USCC (17 chars here) never reaches POST; after fixing it
    // the same form submits the normalised 18-char value.
    let posted: Schemas["KybProjectCreate"] | null = null;
    server.use(
      createKybHandler((body) => {
        posted = body;
      }),
      uboPageHandler(makeUboPage([makeUboResult()])),
    );
    renderKybPage("/kyb");

    const user = await fillCreateForm("91310000MA1FL0Q");
    await user.click(screen.getByTestId("kyb-create-submit"));

    expect(await screen.findByTestId("kyb-uscc-error")).toHaveTextContent(
      "统一社会信用代码格式不正确",
    );
    expect(posted).toBeNull();

    await user.clear(screen.getByTestId("kyb-uscc"));
    await user.type(screen.getByTestId("kyb-uscc"), KYB_VALID_USCC.toLowerCase());
    await user.click(screen.getByTestId("kyb-create-submit"));

    await waitFor(() => expect(posted).not.toBeNull());
    expect(posted).toEqual({ uscc: KYB_VALID_USCC, group_id: "33333333-3333-4333-8333-333333333333" });
  });

  test("edge case: 0% owners are excluded from the list but counted as unrecognised", async () => {
    const unidentified = makeUboResult({
      id: "b8111111-1111-4111-8111-111111111111",
      person_name: "无法识别的人",
      person_entity_id: null,
      ratio: "0",
      control_type: "senior_management_fallback",
      path: [],
    });
    const owner = makeUboResult({
      id: "b9111111-1111-4111-8111-111111111111",
      person_name: "张三",
      ratio: "0.35",
    });

    server.use(uboPageHandler(makeUboPage([unidentified, owner])));
    renderKybPage();

    const rows = await screen.findAllByTestId(/^kyb-row-/);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("张三");
    expect(screen.queryByText("无法识别的人")).toBeNull();
    expect(await screen.findByTestId("kyb-unrecognized")).toHaveTextContent("未识别 1 人");
  });

  test("edge case: an empty path means direct holding", async () => {
    const user = userEvent.setup();
    const direct = makeUboResult({
      id: "ba111111-1111-4111-8111-111111111111",
      person_name: "张三",
      ratio: "0.6",
      path: [],
    });

    server.use(uboPageHandler(makeUboPage([direct])));
    renderKybPage();

    await user.click(await screen.findByTestId(`kyb-expand-${direct.id}`));

    expect(await screen.findByTestId(`kyb-path-direct-${direct.id}`)).toHaveTextContent("直接持股");
  });

  test("edge case: PROJECT_EXISTS links to the existing KYB project", async () => {
    server.use(createKybConflictHandler(KYB_PROJECT_ID));
    renderKybPage("/kyb");

    const user = await fillCreateForm(KYB_VALID_USCC);
    await user.click(screen.getByTestId("kyb-create-submit"));

    const alert = await screen.findByTestId("kyb-project-exists");
    expect(alert).toHaveTextContent("该企业已有 KYB 项目");
    expect(within(alert).getByTestId("kyb-existing-link")).toHaveAttribute(
      "href",
      `/kyb/${KYB_PROJECT_ID}`,
    );
  });

  test("recalculate replaces the list and surfaces cross-shareholding approximation", async () => {
    const user = userEvent.setup();
    const initial = makeUboResult({
      id: "bb111111-1111-4111-8111-111111111111",
      person_name: "张三",
      ratio: "0.3",
    });
    const recalculated = makeUboResult({
      id: "bc111111-1111-4111-8111-111111111111",
      person_name: "李四",
      ratio: "0.5",
    });
    let calls = 0;

    server.use(
      uboPageHandler(makeUboPage([initial])),
      recomputeHandler(makeUboComputation([recalculated], { cycles_truncated: true }), () => {
        calls += 1;
      }),
    );
    renderKybPage();

    await screen.findByTestId(`kyb-row-${initial.id}`);
    await user.click(screen.getByTestId("kyb-recompute"));

    expect(await screen.findByTestId("kyb-cycles")).toHaveTextContent("存在交叉持股，比例为近似值");
    expect(calls).toBe(1);
    expect(await screen.findByTestId(`kyb-row-${recalculated.id}`)).toBeInTheDocument();
    expect(screen.queryByTestId(`kyb-row-${initial.id}`)).toBeNull();
  });

  test("name search lists the identifiers and creates from the chosen candidate", async () => {
    const posted: Schemas["KybProjectCreate"][] = [];
    server.use(
      http.post("/api/v1/kyb/search", () =>
        HttpResponse.json({
          hits: [
            {
              entity_id: null,
              name: "示例科技有限公司",
              uscc: KYB_VALID_USCC,
              lei: "549300ZHRXVJK0XLDL63",
              hk_cr_no: null,
              provider: "tianyancha_mcp",
              confidence: "0.93",
              registered_address: "北京市朝阳区",
              status_text: "存续",
            },
          ],
          skipped: [],
        }),
      ),
      createKybHandler((body) => posted.push(body)),
    );

    renderKybPage("/kyb");
    const user = userEvent.setup({ delay: null });
    await user.click(await screen.findByText("项目组一"));
    await user.type(screen.getByTestId("kyb-search-input"), "示例科技");
    await user.click(screen.getByTestId("kyb-search-button"));

    const hit = await screen.findByTestId("kyb-search-hit");
    // Every identifier is visible so the user can double-check it on the official registry.
    expect(within(hit).getByText(/统一社会信用代码/)).toBeInTheDocument();
    expect(within(hit).getByText(KYB_VALID_USCC)).toBeInTheDocument();
    expect(within(hit).getByText(/LEI：/)).toBeInTheDocument();
    expect(within(hit).getByRole("link", { name: "在 GLEIF 核对" })).toHaveAttribute(
      "href",
      "https://search.gleif.org/#/record/549300ZHRXVJK0XLDL63",
    );

    await user.click(hit);
    await user.click(screen.getByTestId("kyb-create-submit"));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toMatchObject({
      uscc: KYB_VALID_USCC,
      company_name: "示例科技有限公司",
      title: "示例科技有限公司",
    });
  });
});
