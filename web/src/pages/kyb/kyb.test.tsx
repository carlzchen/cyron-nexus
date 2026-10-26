import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { auth, type Schemas } from "@/api/client";
import KybPage from "@/pages/kyb";
import { server } from "@/test/msw/server";
import {
  EXISTING_PROJECT_ID,
  GROUP_ID,
  PERSON_LI_ID,
  PROJECT_ID,
  USCC,
  computeUboHandler,
  computation,
  createKybHandler,
  directPathPage,
  fallbackPage,
  incompletePage,
  ownersPage,
  projectExistsProblem,
  uboHandler,
  zeroRatioPage,
} from "./kyb.msw";

function renderKyb(initialEntry = "/kyb") {
  auth.set("test-token");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/kyb" element={<KybPage />} />
          <Route path="/projects/:id/kyb" element={<KybPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function selectGroupAndFillUscc(uscc = USCC) {
  const user = userEvent.setup({ delay: null });
  await user.click(await screen.findByText("项目组一"));
  await user.type(screen.getByTestId("uscc-input"), uscc);
  return user;
}

describe("UBO list", () => {
  test("AC1: sorts owners by ratio desc and renders Chinese control labels", async () => {
    server.use(uboHandler(ownersPage));
    renderKyb(`/projects/${PROJECT_ID}/kyb`);

    const rows = await screen.findAllByTestId(/^ubo-row-/);
    expect(rows).toHaveLength(3);

    expect(rows[0]).toHaveTextContent("李娜");
    expect(rows[0]).toHaveTextContent("45%");
    expect(within(rows[0]).getByText("间接持股 ≥25%")).toBeInTheDocument();

    expect(rows[1]).toHaveTextContent("王强");
    expect(rows[1]).toHaveTextContent("30%");
    expect(within(rows[1]).getByText("间接持股 ≥25%")).toBeInTheDocument();

    expect(rows[2]).toHaveTextContent("张伟");
    expect(rows[2]).toHaveTextContent("10%");
    expect(within(rows[2]).getByText("一致行动")).toBeInTheDocument();
  });

  test("AC2: incomplete chain shows the banner, missing layers and keeps computed rows", async () => {
    server.use(uboHandler(incompletePage));
    renderKyb(`/projects/${PROJECT_ID}/kyb`);

    const alert = await screen.findByTestId("ubo-incomplete-alert");
    expect(alert).toHaveTextContent("股权链中断，结论不完整");
    expect(within(alert).getByTestId("missing-layer")).toHaveTextContent(
      "第 2 层股东未在公开数据中披露",
    );

    // Rows computed before the interruption are not discarded.
    expect(screen.getAllByTestId(/^ubo-row-/)).toHaveLength(2);
    expect(screen.getByText("李娜")).toBeInTheDocument();
    expect(screen.getByText("陈静")).toBeInTheDocument();
  });

  test("AC3: an owner without person_entity_id is marked pending and has no empty link", async () => {
    server.use(uboHandler(fallbackPage));
    renderKyb(`/projects/${PROJECT_ID}/kyb`);

    const fallbackRow = await screen.findByTestId("ubo-row-owner-fallback");
    expect(within(fallbackRow).getByText("赵敏")).toBeInTheDocument();
    expect(within(fallbackRow).getByText("待客户提供证件信息")).toBeInTheDocument();
    expect(within(fallbackRow).queryByRole("link")).not.toBeInTheDocument();

    const linkedRow = screen.getByTestId("ubo-row-owner-li");
    expect(within(linkedRow).getByRole("link", { name: "李娜" })).toHaveAttribute(
      "href",
      `/projects/${PROJECT_ID}/graph?entity=${PERSON_LI_ID}`,
    );
  });

  test("edge case: a 0% owner is excluded from the list but counted as unrecognized", async () => {
    server.use(uboHandler(zeroRatioPage));
    renderKyb(`/projects/${PROJECT_ID}/kyb`);

    await screen.findByTestId("ubo-row-owner-li");
    expect(screen.queryByText("无法识别主体")).not.toBeInTheDocument();
    expect(await screen.findByTestId("unrecognized-count")).toHaveTextContent("未识别 1 人");
  });

  test("edge case: an empty path expands to 直接持股", async () => {
    server.use(uboHandler(directPathPage));
    renderKyb(`/projects/${PROJECT_ID}/kyb`);

    await screen.findByTestId("ubo-row-owner-li");
    const user = userEvent.setup({ delay: null });
    await user.click(screen.getByTestId("toggle-path-owner-li"));

    expect(await screen.findByTestId("path-direct")).toHaveTextContent("直接持股");
  });

  test("edge case: 重新计算 surfaces cycles_truncated", async () => {
    let computed = 0;
    server.use(
      uboHandler(ownersPage),
      computeUboHandler(computation, () => {
        computed += 1;
      }),
    );
    renderKyb(`/projects/${PROJECT_ID}/kyb`);

    await screen.findByTestId("ubo-row-owner-li");
    const user = userEvent.setup({ delay: null });
    await user.click(screen.getByTestId("recompute-ubo"));

    expect(await screen.findByTestId("ubo-cycles-alert")).toHaveTextContent(
      "存在交叉持股，比例为近似值",
    );
    expect(computed).toBe(1);
  });
});

describe("create KYB project", () => {
  test("creates a project with the normalized USCC and selected group", async () => {
    let body: unknown;
    const emptyPage: Schemas["UboResultPage"] = {
      items: [],
      incomplete: false,
      computed_at: null,
    };
    server.use(createKybHandler((value) => {
      body = value;
    }), uboHandler(emptyPage));
    renderKyb();

    const user = await selectGroupAndFillUscc(USCC.toLowerCase());
    await user.click(screen.getByTestId("submit-kyb"));

    expect(await screen.findByTestId("kyb-created")).toBeInTheDocument();
    expect(body).toMatchObject({ uscc: USCC, group_id: GROUP_ID });
    expect(await screen.findByTestId("ubo-table")).toBeInTheDocument();
  });

  test("AC4: an invalid USCC blocks submission and shows a format hint", async () => {
    let called = false;
    server.use(
      createKybHandler(() => {
        called = true;
      }),
    );
    renderKyb();

    const user = await selectGroupAndFillUscc("12345");
    await user.click(screen.getByTestId("submit-kyb"));

    expect(await screen.findByTestId("uscc-error")).toHaveTextContent(
      "统一社会信用代码格式不正确",
    );
    expect(called).toBe(false);
  });

  test("edge case: 409 PROJECT_EXISTS links to the existing project", async () => {
    server.use(
      http.post("/api/v1/kyb/projects", () =>
        HttpResponse.json(projectExistsProblem, { status: 409 }),
      ),
    );
    renderKyb();

    const user = await selectGroupAndFillUscc();
    await user.click(screen.getByTestId("submit-kyb"));

    expect(await screen.findByTestId("kyb-project-exists")).toHaveTextContent(
      "本机构已有该统一社会信用代码的 KYB 项目",
    );
    expect(screen.getByTestId("existing-kyb-project-link")).toHaveAttribute(
      "href",
      `/projects/${EXISTING_PROJECT_ID}`,
    );
  });
});
