import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { server } from "@/test/msw/server";
import DocumentsPage from "./index";
import {
  DOCUMENT_ID,
  PROJECT_ID,
  QUOTE_TEXT,
  documentListHandler,
  pageHandler,
  pageOneFixture,
  projectDocumentFixture,
} from "./documents.msw";

function renderDocuments(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/projects/:id/documents" element={<DocumentsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const documentPath = `/projects/${PROJECT_ID}/documents`;
const openDocumentPath = `${documentPath}?document_id=${DOCUMENT_ID}&page=1`;

describe("documents page", () => {
  test("AC1: opens a page and shows text, image and the highlighted quote", async () => {
    const user = userEvent.setup();
    server.use(documentListHandler, pageHandler(pageOneFixture));

    renderDocuments(`${documentPath}?quote=${encodeURIComponent(QUOTE_TEXT)}`);

    expect(await screen.findByText(projectDocumentFixture.title)).toBeInTheDocument();

    await user.click(screen.getByTestId(`open-document-${DOCUMENT_ID}`));

    expect(await screen.findByTestId("page-text")).toHaveTextContent(QUOTE_TEXT);
    expect(await screen.findByTestId("quote-highlight")).toHaveTextContent(QUOTE_TEXT);
    expect(screen.getByTestId("page-image")).toHaveAttribute("src", pageOneFixture.image_url);
  });

  test("edge case: a needs_manual page shows a manual-handling warning", async () => {
    server.use(documentListHandler, pageHandler({ ...pageOneFixture, status: "needs_manual" }));

    renderDocuments(openDocumentPath);

    const warning = await screen.findByTestId("needs-manual-alert");
    expect(warning).toHaveTextContent("该页需要人工处理");
    expect(await screen.findByTestId("page-status")).toHaveTextContent("需人工处理");
  });

  test("edge case: an empty image_url renders text only", async () => {
    server.use(documentListHandler, pageHandler({ ...pageOneFixture, image_url: null }));

    renderDocuments(openDocumentPath);

    expect(await screen.findByTestId("page-text")).toHaveTextContent(QUOTE_TEXT);
    expect(screen.queryByTestId("page-image")).not.toBeInTheDocument();
  });
});
