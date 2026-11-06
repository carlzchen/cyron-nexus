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
import { GOLD, NAVY, useSystemDark } from "@/theme";

const { Header, Content, Sider } = Layout;

type SectionGroup = "project" | "evidence" | "delivery";

const PROJECT_SECTIONS: { key: string; labelKey: MessageKey; path: string; group: SectionGroup }[] = [
  { key: "overview", labelKey: "nav.overview", path: "", group: "project" },
  { key: "flags", labelKey: "nav.flags", path: "flags", group: "project" },
  { key: "candidates", labelKey: "nav.candidates", path: "candidates", group: "project" },
  { key: "documents", labelKey: "nav.documents", path: "documents", group: "evidence" },
  { key: "facts", labelKey: "nav.facts", path: "facts", group: "evidence" },
  { key: "graph", labelKey: "nav.graph", path: "graph", group: "evidence" },
  { key: "uploads", labelKey: "nav.uploads", path: "uploads", group: "evidence" },
  { key: "bank", labelKey: "nav.bank", path: "bank", group: "evidence" },
  { key: "qa", labelKey: "nav.qa", path: "qa", group: "evidence" },
  { key: "report", labelKey: "nav.report", path: "report", group: "delivery" },
  { key: "exports", labelKey: "nav.exports", path: "exports", group: "delivery" },
];

const GROUP_LABEL: Record<SectionGroup, MessageKey> = {
  project: "nav.group.project",
  evidence: "nav.group.evidence",
  delivery: "nav.group.delivery",
};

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

/** Top bar plus navigation grouped by task, so a project does not read as eleven equal choices. */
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

  const sectionItem = (section: (typeof PROJECT_SECTIONS)[number]) => ({
    key: section.key,
    label: (
      <Link to={section.path ? `${projectBase}/${section.path}` : (projectBase ?? "")}>
        {t(section.labelKey)}
      </Link>
    ),
  });

  const workspaceItems = [
    { key: "home", label: <Link to="/">{t("nav.home")}</Link> },
    { key: "projects", label: <Link to="/projects">{t("nav.projects")}</Link> },
    { key: "kyb", label: <Link to="/kyb">{t("nav.kyb")}</Link> },
    { key: "templates", label: <Link to="/templates">{t("nav.templates")}</Link> },
  ];

  const adminItems = [
    ...(orgAdmin ? [{ key: "settings", label: <Link to="/settings">{t("nav.settings")}</Link> }] : []),
    ...(orgAdmin || platformAdmin
      ? [{ key: "system", label: <Link to="/system">{t("nav.system")}</Link> }]
      : []),
    ...(platformAdmin ? [{ key: "eval", label: <Link to="/eval">{t("nav.eval")}</Link> }] : []),
  ];

  const projectGroups: MenuProps["items"] = projectBase
    ? (["project", "evidence", "delivery"] as const).map((group) => ({
        type: "group" as const,
        label: t(GROUP_LABEL[group]),
        children: PROJECT_SECTIONS.filter((section) => section.group === group).map(sectionItem),
      }))
    : [];

  const items: MenuProps["items"] = [
    { type: "group", label: t("nav.group.workspace"), children: workspaceItems },
    ...projectGroups,
    ...(adminItems.length > 0
      ? [{ type: "group" as const, label: t("nav.group.admin"), children: adminItems }]
      : []),
  ];

  const logout = () => {
    const session = isOidcMode() ? readOidcSession() : null;
    auth.clear();
    queryClient.clear();
    if (session) {
      submitOidcLogout(session);
      return;
    }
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
          background: dark ? token.colorBgContainer : NAVY,
          borderBottom: `2px solid ${GOLD}`,
        }}
      >
        <Link to="/projects" className="nx-wordmark" aria-label="Cyron Nexus">
          <span>Cyron Nexus</span>
          <small>Due Diligence Intelligence</small>
        </Link>
        <Space size="middle">
          {me.isLoading ? (
            <div data-testid="me-skeleton">
              <Skeleton.Input active size="small" />
            </div>
          ) : me.data ? (
            <Typography.Text
              data-testid="me-summary"
              className="nx-header-user"
              style={{ color: "rgba(255,255,255,0.78)" }}
            >
              {me.data.display_name} · {me.data.org.name}
            </Typography.Text>
          ) : me.isError ? (
            <Typography.Text data-testid="me-error" style={{ color: "rgba(255,255,255,0.6)" }}>
              {t("shell.me_error")}
            </Typography.Text>
          ) : null}
          <LanguageSwitcher />
          <Button ghost size="small" onClick={logout} data-testid="logout-button">
            {t("shell.logout")}
          </Button>
        </Space>
      </Header>
      <Layout>
        <Sider
          width={236}
          theme={dark ? "dark" : "light"}
          style={{ borderInlineEnd: `1px solid ${token.colorBorderSecondary}`, paddingTop: 8 }}
        >
          <Menu
            mode="inline"
            theme={dark ? "dark" : "light"}
            selectedKeys={[selectedKey(location.pathname, projectBase)]}
            items={items}
            style={{ height: "100%", borderInlineEnd: 0, background: "transparent" }}
          />
        </Sider>
        <Content style={{ background: token.colorBgLayout }}>
          <div className="nx-page">{children ?? <Outlet />}</div>
        </Content>
      </Layout>
    </Layout>
  );
}

export default AppLayout;
