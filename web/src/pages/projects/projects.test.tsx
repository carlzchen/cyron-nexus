import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { auth } from "@/api/client";
import ProjectsPage from "@/pages/projects";
import { server } from "@/test/msw/server";
import {
  GROUP_ID,
  createProjectHandler,
  listProjectsHandler,
  projectExistsProblem,
  searchIssuersHandler,
} from "./projects.msw";

function renderProjects() {
  auth.set("test-token");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/projects"]}>
        <Routes>
          <Route path="/projects" element={<ProjectsPage />} />
          <Route path="/projects/:id" element={<div data-testid="navigated-overview" />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function openCreateForm() {
  // `delay: null` removes userEvent's per-event wait; AntD's Modal/Input emit a
  // lot of updates under jsdom and the default pacing makes CI runs exceed the
  // Vitest timeout.
  const user = userEvent.setup({ delay: null });
  await user.click(screen.getByTestId("new-project-button"));
  await user.type(screen.getByPlaceholderText("搜索发行人名称"), "甲{enter}");
  await user.click(await screen.findByTestId("issuer-choice-100001"));
  await user.click(screen.getByText("项目组一"));
  return user;
}

describe("projects list", () => {
  test("AC1: renders two rows with status tags", async () => {
    server.use(listProjectsHandler);
    renderProjects();

    expect(await screen.findByText("甲科技股份有限公司")).toBeInTheDocument();
    expect(screen.getByText("乙材料股份有限公司")).toBeInTheDocument();
    expect(screen.getAllByTestId("project-row")).toHaveLength(2);
    expect(screen.getAllByTestId("status-tag")).toHaveLength(2);
    expect(screen.getByText("待复核")).toBeInTheDocument();
    expect(screen.getByText("解析中")).toBeInTheDocument();
  });
});

describe("new project", () => {
  test("AC2: searches an issuer, selects a group and navigates to the overview", async () => {
    let body: unknown;
    server.use(listProjectsHandler, searchIssuersHandler, createProjectHandler((value) => {
      body = value;
    }));
    renderProjects();

    const user = await openCreateForm();
    await user.click(screen.getByTestId("create-project-submit"));

    expect(await screen.findByTestId("navigated-overview")).toBeInTheDocument();
    expect(body).toMatchObject({
      exchange: "sse",
      external_ref: "100001",
      group_id: GROUP_ID,
      title: "甲科技股份有限公司",
    });
  }, 20_000);

  test("AC4: 409 PROJECT_EXISTS without existing_project_id explains the duplicate", async () => {
    server.use(
      listProjectsHandler,
      searchIssuersHandler,
      http.post("/api/v1/projects", () =>
        HttpResponse.json(projectExistsProblem, { status: 409 }),
      ),
    );
    renderProjects();

    const user = await openCreateForm();
    await user.click(screen.getByTestId("create-project-submit"));

    expect(await screen.findByTestId("project-exists")).toHaveTextContent(
      "本机构已有该发行人的项目",
    );
    expect(screen.queryByTestId("existing-project-link")).not.toBeInTheDocument();
    // The form stays open so the user can pick another issuer.
    expect(screen.getByTestId("create-project-submit")).toBeInTheDocument();
  }, 20_000);
});


test("issuer search explains unavailable exchanges and its current scope", async () => {
  server.use(
    listProjectsHandler,
    http.get("/api/v1/issuers/search", () => HttpResponse.json({
      items: [], page: 1, size: 20, total: 0, unavailable_exchanges: ["szse", "hkex"],
    })),
  );
  renderProjects();
  const user = userEvent.setup({ delay: null });
  await user.click(screen.getByTestId("new-project-button"));
  await user.type(screen.getByPlaceholderText("搜索发行人名称"), "东山精密{enter}");
  expect(await screen.findByTestId("issuer-search-partial")).toHaveTextContent("SZSE、HKEX");
  expect(screen.getByText(/目前此处不覆盖全部已上市公司/)).toBeInTheDocument();
}, 20_000);
