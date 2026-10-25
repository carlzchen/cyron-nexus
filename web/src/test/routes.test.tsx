import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { AppRoutes } from "@/App";
import { auth } from "@/api/client";

test.each([
  ["/login", "page-login", false],
  ["/projects", "page-projects", true],
  ["/projects/1/flags", "page-flags", true],
])("route %s renders", async (path, testId, authenticated) => {
  localStorage.clear();
  if (authenticated) auth.set("test-token");
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <AppRoutes />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(await screen.findByTestId(testId)).toBeInTheDocument();
});
