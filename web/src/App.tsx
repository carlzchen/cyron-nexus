/** Routes (planner-owned; architecture.md section 7). Pages live in src/pages/<name>/index.tsx. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ConfigProvider } from "antd";
import zhCN from "antd/locale/zh_CN";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import CandidatesPage from "@/pages/candidates";
import DocumentsPage from "@/pages/documents";
import FactsPage from "@/pages/facts";
import FlagsPage from "@/pages/flags";
import GraphPage from "@/pages/graph";
import LoginPage from "@/pages/login";
import ProjectOverviewPage from "@/pages/project-overview";
import ProjectsPage from "@/pages/projects";

export const queryClient = new QueryClient({ defaultOptions: { queries: { retry: 1, staleTime: 10_000 } } });

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/projects" element={<ProjectsPage />} />
      <Route path="/projects/:id" element={<ProjectOverviewPage />} />
      <Route path="/projects/:id/documents" element={<DocumentsPage />} />
      <Route path="/projects/:id/facts" element={<FactsPage />} />
      <Route path="/projects/:id/graph" element={<GraphPage />} />
      <Route path="/projects/:id/flags" element={<FlagsPage />} />
      <Route path="/projects/:id/candidates" element={<CandidatesPage />} />
      <Route path="*" element={<Navigate to="/projects" replace />} />
    </Routes>
  );
}

export default function App() {
  return (
    <ConfigProvider locale={zhCN}>
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <AppRoutes />
        </BrowserRouter>
      </QueryClientProvider>
    </ConfigProvider>
  );
}
