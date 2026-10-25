import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { server } from "@/test/msw/server";
import FactsPage from "./index";
import {
  PROJECT_ID,
  UNVERIFIED_DOCUMENT_ID,
  factsHandler,
  unverifiedFact,
  verifiedFact,
} from "./facts.msw";

function renderFacts() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/projects/${PROJECT_ID}/facts`]}>
        <Routes>
          <Route path="/projects/:id/facts" element={<FactsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("facts page", () => {
  test("AC2: filtering by unverified only shows unverified facts with a badge", async () => {
    const user = userEvent.setup();
    const requestedStatuses: Array<string | null> = [];
    server.use(factsHandler((url) => requestedStatuses.push(url.searchParams.get("verify_status"))));

    renderFacts();

    expect(await screen.findByTestId(`fact-subject-${verifiedFact.id}`)).toHaveTextContent("示例科技股份有限公司");
    expect(screen.getByTestId(`fact-subject-${unverifiedFact.id}`)).toBeInTheDocument();

    // antd hides the radio input behind pointer-events:none; click its label text.
    const filter = screen.getByTestId("verify-status-filter");
    await user.click(within(filter).getByText("未验证"));

    await waitFor(() => expect(requestedStatuses).toContain("unverified"));
    await waitFor(() =>
      expect(screen.queryByTestId(`fact-subject-${verifiedFact.id}`)).not.toBeInTheDocument(),
    );

    expect(screen.getByTestId(`fact-subject-${unverifiedFact.id}`)).toHaveTextContent("示例科技股份有限公司");
    const badges = screen.getAllByTestId("fact-unverified");
    expect(badges).toHaveLength(1);
    expect(badges[0]).toHaveTextContent("未验证");
  });

  test("a fact quote links to the document page viewer with the quote highlighted", async () => {
    server.use(factsHandler());

    renderFacts();

    const link = await screen.findByTestId(`fact-quote-${unverifiedFact.id}`);
    const href = link.getAttribute("href") ?? "";
    const url = new URL(href, "http://localhost");

    expect(url.pathname).toBe(`/projects/${PROJECT_ID}/documents`);
    expect(url.searchParams.get("document_id")).toBe(UNVERIFIED_DOCUMENT_ID);
    expect(url.searchParams.get("page")).toBe(String(unverifiedFact.quote.page_start));
    expect(url.searchParams.get("quote")).toBe(unverifiedFact.quote.text);
  });
});
