import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { auth, type Schemas } from "@/api/client";
import ProjectOverviewPage from "@/pages/project-overview";
import { meFixture } from "@/test/msw/handlers";
import { server } from "@/test/msw/server";
import {
  PROJECT_ID,
  completeReviewHandler,
  emptyTasksHandler,
  historyHandler,
  issuesHandler,
  membersHandler,
  openFlagsProblem,
  orgUsersHandler,
  projectComplete,
  projectDetailHandler,
  projectIncomplete,
  projectRunning,
  tasksHandler,
} from "./overview.msw";

function renderOverview() {
  auth.set("test-token");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/projects/${PROJECT_ID}`]}>
        <Routes>
          <Route path="/projects/:id" element={<ProjectOverviewPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function baseHandlers(completeness: "complete" | "incomplete" = "complete") {
  return [
    projectDetailHandler(completeness === "complete" ? projectComplete : projectIncomplete),
    historyHandler,
    membersHandler,
    orgUsersHandler,
    completeness === "complete" ? emptyTasksHandler : tasksHandler,
    ...(completeness === "incomplete" ? [issuesHandler] : []),
  ];
}

describe("project overview", () => {
  test("AC3: incomplete project shows missing files, failed tasks and retry/skip actions", async () => {
    server.use(...baseHandlers("incomplete"));
    renderOverview();

    expect(await screen.findByTestId("incomplete-alert")).toHaveTextContent("数据不完整");

    const issues = await screen.findByTestId("issues-card");
    expect(within(issues).getByText("问询回复（第一轮）")).toBeInTheDocument();
    expect(within(issues).getByText(/http_error/)).toBeInTheDocument();

    const taskRow = await screen.findByTestId("issue-task-t1");
    expect(within(taskRow).getByText(/招股说明书（申报稿）/)).toBeInTheDocument();
    expect(within(taskRow).getByTestId("issue-retry-t1")).toBeInTheDocument();
    expect(within(taskRow).getByTestId("issue-skip-t1")).toBeInTheDocument();
  });

  test("AC3: retrying a failed task calls the retry endpoint", async () => {
    let retried = false;
    server.use(
      ...baseHandlers("incomplete"),
      http.post(new RegExp(`/api/v1/projects/${PROJECT_ID}/tasks/.+:retry$`), () => {
        retried = true;
        return HttpResponse.json({}, { status: 202 });
      }),
    );
    const user = userEvent.setup();
    renderOverview();

    await user.click(await screen.findByTestId("issue-retry-t1"));

    await waitFor(() => expect(retried).toBe(true));
  });

  test("edge: a running project disables start and offers cancel", async () => {
    server.use(
      projectDetailHandler(projectRunning),
      emptyTasksHandler,
      historyHandler,
      membersHandler,
      orgUsersHandler,
    );
    renderOverview();

    await screen.findByText("甲科技股份有限公司");
    const start = screen.getByTestId("start-run");
    expect(start).toBeDisabled();
    expect(screen.getByTestId("cancel-run")).toBeInTheDocument();
  });

  test("new project with a dispatched run cannot be started twice", async () => {
    server.use(
      projectDetailHandler({ ...projectRunning, status: "created", current_run_no: 1, status_reason: null }),
      emptyTasksHandler, historyHandler, membersHandler, orgUsersHandler,
    );
    renderOverview();
    await screen.findByText("甲科技股份有限公司");
    expect(screen.getByTestId("start-run")).toBeDisabled();
    expect(screen.getByText("项目正在自动处理，无需重复发起运行")).toBeInTheDocument();
  });

  test("edge: complete review is visible only to reviewers", async () => {
    server.use(...baseHandlers("complete"));
    const { unmount } = renderOverview();
    expect(await screen.findByTestId("complete-review")).toBeInTheDocument();
    unmount();

    server.use(
      http.get("/api/v1/me", () =>
        HttpResponse.json<Schemas["Me"]>({ ...meFixture, roles: ["analyst"] }),
      ),
    );
    renderOverview();
    await waitFor(() =>
      expect(screen.getByTestId("viewer-roles")).toHaveTextContent("analyst"),
    );
    expect(screen.queryByTestId("complete-review")).not.toBeInTheDocument();
  });

  test("edge: 409 OPEN_FLAGS_REMAIN shows the remaining flag count", async () => {
    server.use(
      ...baseHandlers("complete"),
      http.post(new RegExp(`/api/v1/projects/${PROJECT_ID}/review:complete$`), () =>
        HttpResponse.json(openFlagsProblem, { status: 409 }),
      ),
    );
    const user = userEvent.setup();
    renderOverview();

    await user.click(await screen.findByTestId("complete-review"));

    expect(await screen.findByTestId("complete-review-error")).toHaveTextContent("3 条核查提示");
  });

  test("review completion succeeds for a reviewer", async () => {
    server.use(...baseHandlers("complete"), completeReviewHandler);
    const user = userEvent.setup();
    renderOverview();

    await user.click(await screen.findByTestId("complete-review"));

    await waitFor(() => expect(screen.queryByTestId("complete-review-error")).not.toBeInTheDocument());
  });
});
