import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { server } from "@/test/msw/server";
import { projectIncomplete, projectIssues } from "@/pages/project-overview/overview.msw";
import ReportPage from "./index";

test("automatically builds a draft with incomplete status and evidence links", async () => {
  const root = "/api/v1/projects/p1";
  server.use(
    http.get(root, () => HttpResponse.json(projectIncomplete)),
    http.get(`${root}/documents`, () => HttpResponse.json([{ id: "doc", title: "招股书", parse_status: "partial", page_count: 10, pages_needing_attention: 2 }])),
    http.get(`${root}/issues`, () => HttpResponse.json(projectIssues)),
    http.get(`${root}/flags`, () => HttpResponse.json({ items: [{ id: "f", rule_id: "CN-04", title: "客户供应商", severity: "high", outcome: "hit", review_status: "open", subject: { name: "测试公司" } }], total: 1, page: 1, size: 100 })),
    http.get(`${root}/facts`, () => HttpResponse.json({ items: [{ id: "fact", kind: "shareholder", verify_status: "unverified", quote: { document_id: "doc", document_title: "招股书", page_start: 3, text: "引用原文" } }], total: 1, page: 1, size: 100 })),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/projects/p1/report"]}><Routes><Route path="/projects/:id/report" element={<ReportPage />} /></Routes></MemoryRouter></QueryClientProvider>);
  expect(await screen.findByText("自动核查报告草稿")).toBeInTheDocument();
  expect(screen.getByText(/未批准的自动汇总/)).toBeInTheDocument();
  expect(screen.getByText(/需关注 2 页/)).toBeInTheDocument();
  expect(screen.getByText(/CN-04/)).toBeInTheDocument();
  expect(screen.getByText(/引用原文/).closest("a")).toHaveAttribute("href", expect.stringContaining("page=3"));
});
