import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { delay, http, HttpResponse } from "msw";
import { MemoryRouter } from "react-router-dom";
import { AppRoutes } from "@/App";
import { auth, type Schemas } from "@/api/client";
import { DegradeBadge } from "@/components/DegradeBadge";
import { ProblemAlert } from "@/components/ProblemAlert";
import { StatusTag } from "@/components/StatusTag";
import { meFixture } from "./msw/handlers";
import { server } from "./msw/server";

function renderApp(initialPath: string) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialPath]}>
        <AppRoutes />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const problem: Schemas["Problem"] = {
  type: "https://nexus.local/errors/project_not_found",
  title: "项目不存在",
  status: 404,
  code: "PROJECT_NOT_FOUND",
  detail: "找不到该项目",
  trace_id: "0123456789abcdef0123456789abcdef",
};

describe("auth guard", () => {
  test("redirects unauthenticated /projects to /login", async () => {
    auth.clear();
    renderApp("/projects");

    expect(await screen.findByTestId("page-login")).toBeInTheDocument();
  });

  test("login stores the token and enters the home page", async () => {
    const user = userEvent.setup();
    auth.clear();
    renderApp("/login");

    await user.type(screen.getByTestId("login-token"), "dev-token");
    await user.click(screen.getByTestId("login-submit"));

    expect(auth.get()).toBe("dev-token");
    expect(localStorage.getItem("nexus.token")).toBe("dev-token");
    expect(await screen.findByTestId("page-home")).toBeInTheDocument();
  });

  test("401 clears the token and returns to /login", async () => {
    // Avoid jsdom's unimplemented location.assign; the API middleware calls it
    // when the current path is not /login.
    window.history.replaceState({}, "", "/login");
    auth.set("expired-token");
    server.use(
      http.get("/api/v1/me", () =>
        HttpResponse.json(
          { ...problem, status: 401, code: "TOKEN_EXPIRED", title: "登录已过期", detail: "token 已失效" },
          { status: 401 },
        ),
      ),
    );

    renderApp("/projects");

    expect(await screen.findByTestId("page-login")).toBeInTheDocument();
    expect(auth.get()).toBeNull();
  });
});

describe("ProblemAlert", () => {
  test("shows code, detail and trace_id for a problem+json error", () => {
    render(<ProblemAlert error={problem} />);

    expect(screen.getByTestId("problem-code")).toHaveTextContent("PROJECT_NOT_FOUND");
    expect(screen.getByTestId("problem-detail")).toHaveTextContent("找不到该项目");
    expect(screen.getByTestId("problem-trace")).toHaveTextContent(problem.trace_id);
  });

  test("renders nothing without an error", () => {
    const { container } = render(<ProblemAlert error={null} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("DegradeBadge", () => {
  test("shows L3 and the list of reasons", () => {
    render(
      <DegradeBadge
        level={3}
        reasons={[
          { level: 3, component: "neo4j", reason: "图数据库不可用，已切到 PG 快照", at: "2026-10-25T00:00:00Z" },
          { level: 2, component: "model_server", reason: "向量服务不可用", at: "2026-10-25T00:00:00Z" },
        ]}
      />,
    );

    expect(screen.getByTestId("degrade-level")).toHaveTextContent("L3");
    expect(screen.getByTestId("degrade-reasons")).toHaveTextContent("neo4j");
    expect(screen.getByTestId("degrade-reasons")).toHaveTextContent("图数据库不可用");
    expect(screen.getByTestId("degrade-reasons")).toHaveTextContent("model_server");
  });

  test("accepts plain string reasons", () => {
    render(<DegradeBadge level={1} reasons={["交易所接口超时"]} />);
    expect(screen.getByTestId("degrade-reasons")).toHaveTextContent("交易所接口超时");
  });
});

describe("useMe", () => {
  test("shows a skeleton while /me is loading", async () => {
    auth.set("dev-token");
    server.use(
      http.get("/api/v1/me", async () => {
        await delay(50);
        return HttpResponse.json(meFixture);
      }),
    );

    renderApp("/projects");

    expect(screen.getByTestId("me-skeleton")).toBeInTheDocument();
    expect(await screen.findByTestId("me-summary")).toHaveTextContent("测试用户");
  });
});

describe("StatusTag", () => {
  test("renders a Chinese label for project statuses", () => {
    render(<StatusTag status="reviewing" />);
    expect(screen.getByTestId("status-tag")).toHaveTextContent("待复核");
  });
});
