/** Routes (planner-owned; architecture.md section 7). Pages live in src/pages/<name>/index.tsx. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ConfigProvider, Result, Skeleton } from "antd";
import { useEffect, type ReactNode } from "react";
import { useMe } from "@/api/hooks";
import { antdLocale, I18nProvider, useI18n } from "@/i18n";
import { buildTheme, useSystemDark } from "@/theme";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { AppLayout, RequireAuth } from "@/components";
import CandidatesPage from "@/pages/candidates";
import DocumentsPage from "@/pages/documents";
import FactsPage from "@/pages/facts";
import FlagsPage from "@/pages/flags";
import GraphPage from "@/pages/graph";
import LoginCallbackPage from "@/pages/login/callback";
import LoginPage from "@/pages/login";
import ProjectOverviewPage from "@/pages/project-overview";
import BankPage from "@/pages/bank";
import EvalPage from "@/pages/eval";
import ExportsPage from "@/pages/exports";
import KybPage from "@/pages/kyb";
import QaPage from "@/pages/qa";
import SettingsPage from "@/pages/settings";
import SystemPage from "@/pages/system";
import TemplatesPage from "@/pages/templates";
import UploadsPage from "@/pages/uploads";
import ProjectsPage from "@/pages/projects";
import ReportPage from "@/pages/report";
import HomePage from "@/pages/home";
import BriefPage from "@/pages/brief";
import QuickPage from "@/pages/quick";

export const queryClient = new QueryClient({ defaultOptions: { queries: { retry: 1, staleTime: 10_000 } } });

function ProtectedLayout() {
  return (
    <RequireAuth>
      <AppLayout />
    </RequireAuth>
  );
}

function PlatformAdminRoute({ children }: { children: ReactNode }) {
  const me = useMe();
  const { t } = useI18n();
  if (me.isLoading) return <Skeleton active />;
  if (!me.data?.roles.includes("platform_admin")) {
    return <Result status="403" title={t("app.forbidden")} />;
  }
  return <>{children}</>;
}

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/login/callback" element={<LoginCallbackPage />} />
      <Route path="/" element={<RequireAuth><HomePage /></RequireAuth>} />
      <Route path="/brief/:id" element={<RequireAuth><BriefPage /></RequireAuth>} />
      <Route path="/quick" element={<RequireAuth><QuickPage /></RequireAuth>} />
      <Route path="/projects" element={<ProtectedLayout />}>
        <Route index element={<ProjectsPage />} />
      </Route>
      <Route element={<ProtectedLayout />}>
        <Route path="/templates" element={<TemplatesPage />} />
        <Route path="/kyb" element={<KybPage />} />
        <Route path="/kyb/:id" element={<KybPage />} />
        <Route path="/settings" element={<SettingsPage />} />
        <Route path="/system" element={<SystemPage />} />
        <Route path="/eval" element={<PlatformAdminRoute><EvalPage /></PlatformAdminRoute>} />
      </Route>
      <Route path="/projects/:id" element={<ProtectedLayout />}>
        <Route index element={<ProjectOverviewPage />} />
        <Route path="documents" element={<DocumentsPage />} />
        <Route path="facts" element={<FactsPage />} />
        <Route path="graph" element={<GraphPage />} />
        <Route path="flags" element={<FlagsPage />} />
        <Route path="candidates" element={<CandidatesPage />} />
        <Route path="uploads" element={<UploadsPage />} />
        <Route path="bank" element={<BankPage />} />
        <Route path="qa" element={<QaPage />} />
        <Route path="exports" element={<ExportsPage />} />
        <Route path="report" element={<ReportPage />} />
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}

export default function App() {
  return (
    <I18nProvider>
      <LocalizedApp />
    </I18nProvider>
  );
}

/** antd's component copy and colour algorithm follow the display language and OS colour scheme. */
function LocalizedApp() {
  const { locale } = useI18n();
  const dark = useSystemDark();

  useEffect(() => {
    // Native controls, scrollbars and form widgets follow the same scheme as antd.
    document.documentElement.style.colorScheme = dark ? "dark" : "light";
  }, [dark]);

  return (
    <ConfigProvider
      locale={antdLocale(locale)}
      theme={buildTheme(dark)}
    >
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <AppRoutes />
        </BrowserRouter>
      </QueryClientProvider>
    </ConfigProvider>
  );
}
