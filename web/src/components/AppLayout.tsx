import type { ReactNode } from "react";
import { Button, Layout, Menu, Skeleton, Space, Typography } from "antd";
import type { MenuProps } from "antd";
import { useQueryClient } from "@tanstack/react-query";
import { Link, Outlet, useLocation, useNavigate, useParams } from "react-router-dom";
import { auth } from "@/api/client";
import { useMe } from "@/api/hooks";

const { Header, Content, Sider } = Layout;

const PROJECT_SECTIONS = [
  { key: "overview", label: "概览", path: "" },
  { key: "documents", label: "文档", path: "documents" },
  { key: "facts", label: "事实", path: "facts" },
  { key: "graph", label: "关系图", path: "graph" },
  { key: "flags", label: "红旗", path: "flags" },
  { key: "candidates", label: "候选复核", path: "candidates" },
] as const;

function selectedKey(pathname: string, projectBase: string | null): string {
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

  const projectBase = id ? `/projects/${id}` : null;

  const items: MenuProps["items"] = [
    { key: "projects", label: <Link to="/projects">项目列表</Link> },
    ...(projectBase
      ? PROJECT_SECTIONS.map((section) => ({
          key: section.key,
          label: (
            <Link to={section.path ? `${projectBase}/${section.path}` : projectBase}>{section.label}</Link>
          ),
        }))
      : []),
  ];

  const logout = () => {
    auth.clear();
    queryClient.clear();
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
          background: "#001529",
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
              用户信息加载失败
            </Typography.Text>
          ) : null}
          <Button size="small" onClick={logout} data-testid="logout-button">
            退出
          </Button>
        </Space>
      </Header>
      <Layout>
        <Sider width={200} theme="light">
          <Menu
            mode="inline"
            selectedKeys={[selectedKey(location.pathname, projectBase)]}
            items={items}
            style={{ height: "100%", borderInlineEnd: 0 }}
          />
        </Sider>
        <Content style={{ padding: 24, background: "#f5f5f5" }}>{children ?? <Outlet />}</Content>
      </Layout>
    </Layout>
  );
}

export default AppLayout;
