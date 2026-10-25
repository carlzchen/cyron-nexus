import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { AppRoutes } from "@/App";

test.each([
  ["/login", "page-login"],
  ["/projects", "page-projects"],
  ["/projects/1/flags", "page-flags"],
])("route %s renders", (path, testId) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <AppRoutes />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.getByTestId(testId)).toBeInTheDocument();
});
