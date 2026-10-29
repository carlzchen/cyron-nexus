import type { ReactNode } from "react";
import { Button, Layout, Menu, Skeleton, Space, Typography, theme } from "antd";
import type { MenuProps } from "antd";
import { useQueryClient } from "@tanstack/react-query";
import { Link, Outlet, useLocation, useNavigate, useParams } from "react-router-dom";
import { isOidcMode, readOidcSession, submitOidcLogout } from "@/api/oidc";
import { auth } from "@/api/client";
import { useMe } from "@/api/hooks";
import { LanguageSwitcher, useI18n } from "@/i18n";
import type { MessageKey } from "@/i18n/messages";
import { useSystemDark } from "@/theme";

const { Header, Content, Sider } = Layout;

const PROJECT_SECTIONS: { key: string; labelKey: MessageKey; path: string }[] = [
  { key: "overview", labelKey: "nav.overview", path: "" },
  { key: "documents", labelKey: "nav.documents", path: "documents" },
  { key: "facts", labelKey: "nav.facts", path: "facts" },
  { key: "graph", labelKey: "nav.graph", path: "graph" },
  { key: "flags", labelKey: "nav.flags", path: "flags" },
  { key: "candidates", labelKey: "nav.candidates", path: "candidates" },
  { key: "uploads", labelKey: "nav.uploads", path: "uploads" },
  { key: "bank", labelKey: "nav.bank", path: "bank" },
  { key: "qa", labelKey: "nav.qa", path: "qa" },
  { key: "report", labelKey: "nav.report", path: "report" },
  { key: "exports", labelKey: "nav.exports", path: "exports" },
];

function selectedKey(pathname: string, projectBase: string | null): string {
  for (const key of ["templates", "kyb", "settings", "system", "eval"]) {
    if (pathname === `/${key}` || pathname.startsWith(`/${key}/`)) return key;
  }
  if (projectBase === null) return "projects";
  for (const section of PROJECT_SECTIONS) {
    const target = section.path ? `${projectBase}/${section.path}` : projectBase;
    if (pathname === target || (section.path !== "" && pathname.startsWith(`${target}/`))) {
      return section.key;
    }
  }
  return "overview";
}

/** Top bar plus project side navigation shared by all authenticated pages. */
export function AppLayout({ children }: { children?: ReactNode }) {
  const { id } = useParams<{ id?: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const me = useMe();
  const { t } = useI18n();
  const { token } = theme.useToken();
  const dark = useSystemDark();

  const projectBase = id ? `/projects/${id}` : null;

  const roles = me.data?.roles ?? [];
  const orgAdmin = roles.includes("org_admin");
  const platformAdmin = roles.includes("platform_admin");
  const items: MenuProps["items"] = [
    { key: "projects", label: <Link to="/projects">{t("nav.projects")}</Link> },
    { key: "kyb", label: <Link to="/kyb">{t("nav.kyb")}</Link> },
    { key: "templates", label: <Link to="/templates">{t("nav.templates")}</Link> },
    ...(orgAdmin ? [{ key: "settings", label: <Link to="/settings">{t("nav.settings")}</Link> }] : []),
    ...(orgAdmin || platformAdmin
      ? [{ key: "system", label: <Link to="/system">{t("nav.system")}</Link> }]
      : []),
    ...(platformAdmin ? [{ key: "eval", label: <Link to="/eval">{t("nav.eval")}</Link> }] : []),
    ...(projectBase
      ? PROJECT_SECTIONS.map((section) => ({
          key: section.key,
          label: (
            <Link to={section.path ? `${projectBase}/${section.path}` : projectBase}>
              {t(section.labelKey)}
            </Link>
          ),
        }))
      : []),
  ];

  const logout = () => {
    const session = isOidcMode() ? readOidcSession() : null;
    auth.clear();
    queryClient.clear();
    if (session) { submitOidcLogout(session); return; }
    navigate("/login", { replace: true });
  };

  return (
    <Layout style={{ minHeight: "100vh" }} data-testid="app-layout">
      <Header
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 16,
          paddingInline: 24,
          background: dark ? token.colorBgContainer : "#001529",
        }}
      >
        <Typography.Text style={{ color: "#fff", fontSize: 18, fontWeight: 600 }}>
          Cyron Nexus
        </Typography.Text>
        <Space size="middle">
          {me.isLoading ? (
            <div data-testid="me-skeleton">
              <Skeleton.Input active size="small" />
            </div>
          ) : me.data ? (
            <Typography.Text data-testid="me-summary" style={{ color: "rgba(255,255,255,0.85)" }}>
              {me.data.display_name} · {me.data.org.name}
            </Typography.Text>
          ) : me.isError ? (
            <Typography.Text data-testid="me-error" style={{ color: "rgba(255,255,255,0.65)" }}>
              {t("shell.me_error")}
            </Typography.Text>
          ) : null}
          <LanguageSwitcher />
          <Button size="small" onClick={logout} data-testid="logout-button">
            {t("shell.logout")}
          </Button>
        </Space>
      </Header>
      <Layout>
        <Sider width={200} theme={dark ? "dark" : "light"}>
          <Menu
            mode="inline"
            theme={dark ? "dark" : "light"}
            selectedKeys={[selectedKey(location.pathname, projectBase)]}
            items={items}
            style={{ height: "100%", borderInlineEnd: 0 }}
          />
        </Sider>
        <Content style={{ padding: 24, background: token.colorBgLayout }}>{children ?? <Outlet />}</Content>
      </Layout>
    </Layout>
  );
}

export default AppLayout;
