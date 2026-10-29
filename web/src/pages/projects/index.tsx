/** Page: projects — list existing projects and create a new one (plan.md T24). */
import { useState } from "react";
import {
  Alert,
  Button,
  Card,
  Input,
  Modal,
  Radio,
  Space,
  Table,
  Tag,
  Typography,
  theme,
} from "antd";
import type { TableProps } from "antd";
import { useMutation, useQuery } from "@tanstack/react-query";
import dayjs from "dayjs";
import { Link, useNavigate } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { useMe } from "@/api/hooks";
import { ProblemAlert, StatusTag } from "@/components";
import { useI18n } from "@/i18n";

export const PROJECTS_QUERY_KEY = ["projects"] as const;

function problemOf(error: unknown): { code?: string; detail?: string; existingProjectId?: string } {
  if (typeof error !== "object" || error === null) return {};
  const value = error as { code?: unknown; detail?: unknown; existing_project_id?: unknown };
  return {
    code: typeof value.code === "string" ? value.code : undefined,
    detail: typeof value.detail === "string" ? value.detail : undefined,
    existingProjectId:
      typeof value.existing_project_id === "string" ? value.existing_project_id : undefined,
  };
}

function NewProjectModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const navigate = useNavigate();
  const me = useMe();
  const [q, setQ] = useState("");
  const [selectedIssuer, setSelectedIssuer] = useState<Schemas["IssuerCandidate"] | null>(null);
  const [groupId, setGroupId] = useState<string | undefined>(undefined);
  const [title, setTitle] = useState("");

  const search = useQuery({
    queryKey: ["issuers", "search", q],
    queryFn: async (): Promise<Schemas["IssuerCandidatePage"]> =>
      unwrap(await api.GET("/issuers/search", { params: { query: { q } } })),
    enabled: open && q.trim().length > 0,
  });

  const create = useMutation({
    mutationFn: async (body: Schemas["ProjectCreate"]): Promise<Schemas["Project"]> =>
      unwrap(await api.POST("/projects", { body })),
    onSuccess: (project) => {
      onClose();
      navigate(`/projects/${project.id}`);
    },
  });

  const groups = me.data?.groups ?? [];
  const { t } = useI18n();
  const { token } = theme.useToken();
  const error = problemOf(create.error);
  const isProjectExists = error.code === "PROJECT_EXISTS";

  const submit = () => {
    if (!selectedIssuer || !groupId) return;
    create.mutate({
      exchange: selectedIssuer.exchange,
      external_ref: selectedIssuer.external_ref,
      group_id: groupId,
      title: title.trim() || selectedIssuer.name,
    });
  };

  const close = () => {
    create.reset();
    onClose();
  };

  return (
    <Modal
      title={t("projects.new")}
      open={open}
      onCancel={close}
      width={720}
      data-testid="new-project-modal"
      footer={
        <Space>
          <Button onClick={close}>{t("projects.cancel")}</Button>
          <Button
            type="primary"
            onClick={submit}
            loading={create.isPending}
            disabled={!selectedIssuer || !groupId}
            data-testid="create-project-submit"
          >
            {t("projects.create_start")}
          </Button>
        </Space>
      }
    >
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        {isProjectExists ? (
          <Alert
            data-testid="project-exists"
            type="warning"
            showIcon
            message={t("projects.exists_title")}
            description={
              error.existingProjectId ? (
                <Link to={`/projects/${error.existingProjectId}`} data-testid="existing-project-link">
                  {t("projects.open_existing")}
                </Link>
              ) : (
                t("projects.exists_hint")
              )
            }
          />
        ) : null}
        <ProblemAlert error={isProjectExists ? undefined : create.error} />

        <div>
          <Typography.Text strong>{t("projects.step1")}</Typography.Text>
          <Input.Search
            style={{ marginTop: 8 }}
            placeholder={t("projects.search_placeholder")}
            allowClear
            enterButton={t("projects.search")}
            loading={search.isFetching}
            onSearch={(value) => {
              setQ(value.trim());
              setSelectedIssuer(null);
            }}
          />
          {search.isFetching ? <Typography.Text type="secondary">{t("projects.searching")}</Typography.Text> : null}
          {search.error ? <ProblemAlert error={search.error} /> : null}
          {search.data?.unavailable_exchanges?.length ? (
            <Alert
              type="warning"
              showIcon
              data-testid="issuer-search-partial"
              message={t("projects.exchanges_unavailable")}
              description={t("projects.exchanges_unavailable_desc", {
                names: search.data.unavailable_exchanges.map((name) => name.toUpperCase()).join("、"),
              })}
              style={{ marginTop: 8 }}
            />
          ) : null}
          {search.data ? (
            <div data-testid="issuer-results" style={{ marginTop: 8, maxHeight: 260, overflow: "auto" }}>
              {search.data.items.length === 0 ? (
                <Typography.Text type="secondary">{t("projects.no_results")}</Typography.Text>
              ) : (
                search.data.items.map((item) => {
                  const selected =
                    selectedIssuer?.exchange === item.exchange &&
                    selectedIssuer?.external_ref === item.external_ref;
                  return (
                    <div
                      key={`${item.exchange}-${item.external_ref}`}
                      data-testid={`issuer-row-${item.external_ref}`}
                      style={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 12,
                        padding: "8px 0",
                        borderBottom: `1px solid ${token.colorBorderSecondary}`,
                      }}
                    >
                      <div>
                        <Typography.Text strong>{item.name}</Typography.Text>
                        <div>
                          <Typography.Text type="secondary">
                            {item.exchange.toUpperCase()} · {item.external_ref} · {t("projects.sponsor")}
                            {item.sponsor ?? "—"}
                          </Typography.Text>
                        </div>
                      </div>
                      <Space>
                        {selected ? <Tag color="blue">{t("projects.selected")}</Tag> : null}
                        <Button
                          size="small"
                          type={selected ? "primary" : "default"}
                          data-testid={`issuer-choice-${item.external_ref}`}
                          onClick={() => {
                            setSelectedIssuer(item);
                            setTitle(item.name);
                          }}
                        >
                          {t("projects.choose")}
                        </Button>
                      </Space>
                    </div>
                  );
                })
              )}
            </div>
          ) : null}
        </div>

        <div>
          <Typography.Text strong>{t("projects.step2")}</Typography.Text>
          <div style={{ marginTop: 8 }}>
            {groups.length === 0 ? (
              <Typography.Text type="secondary">{t("projects.no_groups")}</Typography.Text>
            ) : (
              <Radio.Group
                value={groupId}
                onChange={(event) => setGroupId(event.target.value as string)}
              >
                <Space wrap>
                  {groups.map((group) => (
                    <Radio.Button key={group.id} value={group.id} data-testid={`group-${group.code}`}>
                      {group.name}
                    </Radio.Button>
                  ))}
                </Space>
              </Radio.Group>
            )}
          </div>
        </div>

        <div>
          <Typography.Text strong>{t("projects.step3")}</Typography.Text>
          <Input
            style={{ marginTop: 8 }}
            data-testid="project-title-input"
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            placeholder={t("projects.title_placeholder")}
          />
        </div>
      </Space>
    </Modal>
  );
}

export default function ProjectsPage() {
  const navigate = useNavigate();
  const { t } = useI18n();
  const [creating, setCreating] = useState(false);

  const list = useQuery({
    queryKey: PROJECTS_QUERY_KEY,
    queryFn: async (): Promise<Schemas["ProjectPage"]> =>
      unwrap(await api.GET("/projects", { params: { query: {} } })),
  });

  const columns: TableProps<Schemas["Project"]>["columns"] = [
    {
      title: t("projects.col_project"),
      dataIndex: "title",
      render: (_, record) => <Link to={`/projects/${record.id}`}>{record.title}</Link>,
    },
    {
      title: t("projects.col_issuer_ref"),
      dataIndex: "external_ref",
      render: (value: string | null | undefined, record) =>
        value ?? <Typography.Text type="secondary">{record.issuer_key}</Typography.Text>,
    },
    {
      title: t("projects.col_status"),
      dataIndex: "status",
      render: (status: Schemas["Project"]["status"]) => <StatusTag status={status} />,
    },
    {
      title: t("projects.col_completeness"),
      dataIndex: "completeness",
      render: (value: Schemas["Project"]["completeness"]) =>
        value === "complete" ? (
          <Tag color="success">{t("projects.complete")}</Tag>
        ) : (
          <Tag color="warning">{t("projects.incomplete")}</Tag>
        ),
    },
    {
      title: t("projects.col_updated"),
      dataIndex: "updated_at",
      render: (value: string) => dayjs(value).format("YYYY-MM-DD HH:mm"),
    },
  ];

  return (
    <div data-testid="page-projects">
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <div className="nx-hero">
          <div>
            <div className="nx-eyebrow">{t("projects.hero_eyebrow")}</div>
            <Typography.Title level={1} style={{ margin: "8px 0 6px" }}>
              {t("projects.hero_title")}
            </Typography.Title>
            <Typography.Text type="secondary">{t("projects.hero_subtitle")}</Typography.Text>
          </div>
          <Space wrap>
            <Button onClick={() => navigate("/kyb")} data-testid="new-kyb-button">
              {t("projects.new_kyb")}
            </Button>
            <Button type="primary" data-testid="new-project-button" onClick={() => setCreating(true)}>
              {t("projects.new")}
            </Button>
          </Space>
        </div>

        <ProblemAlert error={list.error} />

        <Card title={t("projects.recent")} styles={{ header: { borderBottom: "none" } }}>
          <Table<Schemas["Project"]>
            rowKey="id"
            data-testid="projects-table"
            loading={list.isLoading}
            columns={columns}
            dataSource={list.data?.items ?? []}
            pagination={false}
            onRow={(record) => ({
              "data-testid": "project-row",
              onClick: () => navigate(`/projects/${record.id}`),
            })}
          />
        </Card>
      </Space>

      <NewProjectModal open={creating} onClose={() => setCreating(false)} />
    </div>
  );
}
