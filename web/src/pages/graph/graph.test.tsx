import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import type { ElementDefinition } from "cytoscape";
import { server } from "@/test/msw/server";
import GraphPage, { toElements } from ".";
import {
  ISSUER_ID,
  PERSON_ID,
  PROJECT_ID,
  STRONG_EDGE_KEY,
  WEAK_EDGE_KEY,
  graphHandlers,
  subgraphFixture,
} from "./graph.msw";

// jsdom has no canvas: the page's Cytoscape instance is stubbed. The task only
// requires testing toElements() and the edge-click evidence panel here.
const cyMock = vi.hoisted(() => {
  type EdgeTapHandler = (event: { target: { id: () => string } }) => void;
  let edgeTap: EdgeTapHandler | null = null;
  const on = vi.fn((events: string, selector: string, handler: EdgeTapHandler) => {
    if (events === "tap" && selector === "edge") edgeTap = handler;
  });
  return {
    on,
    destroy: vi.fn(),
    emitEdgeTap(edgeKey: string) {
      if (edgeTap === null) throw new Error("edge tap handler not bound");
      edgeTap({ target: { id: () => edgeKey } });
    },
  };
});

vi.mock("cytoscape", () => ({ default: vi.fn(() => cyMock) }));

function classesOf(element: ElementDefinition | undefined): string[] {
  if (element === undefined) throw new Error("element not found");
  const classes = element.classes;
  if (Array.isArray(classes)) return classes;
  return (classes ?? "").split(/\s+/).filter(Boolean);
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[`/projects/${PROJECT_ID}/graph`]}>
        <Routes>
          <Route path="/projects/:id/graph" element={<GraphPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("toElements", () => {
  it("AC1 marks weak edges and issuer nodes with their classes", () => {
    const elements = toElements(subgraphFixture);

    const issuer = elements.find((element) => element.data.id === ISSUER_ID);
    expect(issuer).toBeDefined();
    expect(classesOf(issuer)).toContain("issuer");

    const weakEdge = elements.find((element) => element.data.id === WEAK_EDGE_KEY);
    expect(weakEdge).toBeDefined();
    expect(classesOf(weakEdge)).toContain("weak");
    expect(weakEdge?.data.source).toBe(PERSON_ID);
    expect(weakEdge?.data.target).toBe(ISSUER_ID);

    const strongEdge = elements.find((element) => element.data.id === STRONG_EDGE_KEY);
    expect(strongEdge).toBeDefined();
    expect(classesOf(strongEdge)).not.toContain("weak");

    const person = elements.find((element) => element.data.id === PERSON_ID);
    expect(classesOf(person)).not.toContain("issuer");
  });
});

describe("GraphPage", () => {
  it("AC2 shows fact quotes and page numbers after clicking an edge", async () => {
    server.use(...graphHandlers);
    renderPage();

    await screen.findByTestId("graph-canvas");
    await waitFor(() =>
      expect(cyMock.on).toHaveBeenCalledWith("tap", "edge", expect.any(Function)),
    );
    act(() => cyMock.emitEdgeTap(WEAK_EDGE_KEY));

    const panel = await screen.findByTestId("edge-evidence-panel");
    const quote = await within(panel).findByTestId("fact-quote");
    expect(quote).toHaveTextContent("张某持有发行人 5% 的股份。");
    expect(within(panel).getByTestId("fact-pages")).toHaveTextContent("第 12–13 页");
    expect(within(panel).getByTestId("fact-document")).toHaveTextContent(
      "示例科技股份有限公司招股说明书",
    );
    expect(within(panel).getByTestId("evidence-registry")).toHaveTextContent("qcc_mcp");
  });

  it("opens the same evidence panel from the accessible edge list", async () => {
    server.use(...graphHandlers);
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /持股/ }));

    const panel = await screen.findByTestId("edge-evidence-panel");
    expect(within(panel).getByTestId("edge-strength")).toHaveTextContent("弱关系");
    expect(await within(panel).findByTestId("fact-pages")).toHaveTextContent("第 12–13 页");
  });

  it("edge case: shows a truncation notice when truncated=true", async () => {
    server.use(...graphHandlers);
    server.use(
      http.get("/api/v1/projects/:project_id/graph", () =>
        HttpResponse.json({ ...subgraphFixture, truncated: true }),
      ),
    );
    renderPage();

    const notice = await screen.findByTestId("graph-truncated");
    expect(notice).toHaveTextContent("子图已截断");
    expect(screen.queryByTestId("graph-degrade")).not.toBeInTheDocument();
  });

  it("edge case: shows a degrade marker when backend=pg_snapshot", async () => {
    server.use(...graphHandlers);
    server.use(
      http.get("/api/v1/projects/:project_id/graph", () =>
        HttpResponse.json({ ...subgraphFixture, backend: "pg_snapshot" }),
      ),
    );
    renderPage();

    const degrade = await screen.findByTestId("graph-degrade");
    expect(degrade).toHaveTextContent("pg_snapshot");
    expect(within(degrade).getByTestId("degrade-level")).toHaveTextContent("L3");
    expect(screen.getByTestId("graph-backend")).toHaveTextContent("pg_snapshot");
    expect(screen.queryByTestId("graph-truncated")).not.toBeInTheDocument();
  });
});
