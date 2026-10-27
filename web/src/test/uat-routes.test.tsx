import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, useParams } from "react-router-dom";
import { AppRoutes } from "@/App";
import { auth, type Schemas } from "@/api/client";
import { meFixture } from "./msw/handlers";
import { server } from "./msw/server";

// Page behaviour is covered in each page's suite. Here the real shell must wire
// paths, project parameters, navigation and role/auth guards together.
vi.mock("@/pages/uploads", () => ({ default: function ProjectPageStub() { return <div data-testid="uat-uploads">{useParams().id}</div>; } }));
vi.mock("@/pages/bank", () => ({ default: function ProjectPageStub() { return <div data-testid="uat-bank">{useParams().id}</div>; } }));
vi.mock("@/pages/qa", () => ({ default: function ProjectPageStub() { return <div data-testid="uat-qa">{useParams().id}</div>; } }));
vi.mock("@/pages/exports", () => ({ default: function ProjectPageStub() { return <div data-testid="uat-exports">{useParams().id}</div>; } }));
vi.mock("@/pages/kyb", () => ({ default: function ProjectPageStub() { return <div data-testid="uat-kyb">{useParams().id}</div>; } }));
vi.mock("@/pages/templates", () => ({ default: () => <div data-testid="uat-templates" /> }));
vi.mock("@/pages/settings", () => ({ default: () => <div data-testid="uat-settings" /> }));
vi.mock("@/pages/system", () => ({ default: () => <div data-testid="uat-system" /> }));
vi.mock("@/pages/eval", () => ({ default: () => <div data-testid="uat-eval" /> }));

const projectId = "44444444-4444-4444-8444-444444444444";
const routes = [
  [`/projects/${projectId}/uploads`, "uploads", true],
  [`/projects/${projectId}/bank`, "bank", true],
  [`/projects/${projectId}/qa`, "qa", true],
  [`/projects/${projectId}/exports`, "exports", true],
  ["/templates", "templates", false],
  ["/kyb", "kyb", false],
  [`/kyb/${projectId}`, "kyb", true],
  ["/settings", "settings", false],
  ["/system", "system", false],
  ["/eval", "eval", false],
] as const;

function show(path: string, roles: Schemas["Me"]["roles"] = ["analyst"]) {
  server.use(http.get("/api/v1/me", () => HttpResponse.json({ ...meFixture, roles })));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[path]}><AppRoutes /></MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => auth.set("uat-test-token"));

test.each(routes)("AC1: %s opens its registered page", async (path, page, hasProject) => {
  show(path, ["analyst", "org_admin", "platform_admin"]);
  const target = await screen.findByTestId(`uat-${page}`);
  if (hasProject) expect(target).toHaveTextContent(projectId);
});

test.each(routes)("AC2: %s requires login", async (path) => {
  auth.clear();
  show(path);
  expect(await screen.findByTestId("page-login")).toBeInTheDocument();
});

test("AC1: project sidebar links open the new pages and preserve the project id", async () => {
  const user = userEvent.setup();
  show(`/projects/${projectId}/uploads`);
  for (const [label, page] of [["银行流水", "bank"], ["案件问答", "qa"], ["底稿导出", "exports"], ["私有资料", "uploads"]]) {
    await user.click(await screen.findByRole("link", { name: label }));
    expect(await screen.findByTestId(`uat-${page}`)).toHaveTextContent(projectId);
  }
});

test.each([
  [["analyst"], false, false, false],
  [["org_admin"], true, true, false],
  [["platform_admin"], false, true, true],
] as const)("AC3: menu visibility for %j", async (roles, settings, system, evaluation) => {
  show("/kyb", [...roles]);
  await screen.findByTestId("me-summary");
  expect(screen.queryByRole("link", { name: "机构设置" }) !== null).toBe(settings);
  expect(screen.queryByRole("link", { name: "系统健康" }) !== null).toBe(system);
  expect(screen.queryByRole("link", { name: "评测面板" }) !== null).toBe(evaluation);
  expect(screen.getByRole("link", { name: "模板管理" })).toHaveAttribute("href", "/templates");
});

test.each(["analyst", "org_admin"] as const)("AC3: %s cannot directly open evaluation", async (role) => {
  show("/eval", [role]);
  expect(await screen.findByText("无权访问此页面")).toBeInTheDocument();
  expect(screen.queryByTestId("uat-eval")).not.toBeInTheDocument();
});

test("KYB detail navigation points to the canonical project routes", async () => {
  show(`/kyb/${projectId}`);
  expect(await screen.findByRole("link", { name: "私有资料" })).toHaveAttribute("href", `/projects/${projectId}/uploads`);
});

test("unknown paths keep the unauthenticated login fallback", async () => {
  auth.clear();
  show("/not-a-page");
  expect(await screen.findByTestId("page-login")).toBeInTheDocument();
});
