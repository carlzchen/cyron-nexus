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
} from "antd";
import type { TableProps } from "antd";
import { useMutation, useQuery } from "@tanstack/react-query";
import dayjs from "dayjs";
import { Link, useNavigate } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { useMe } from "@/api/hooks";
import { ProblemAlert, StatusTag } from "@/components";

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
      title="新建项目"
      open={open}
      onCancel={close}
      width={720}
      data-testid="new-project-modal"
      footer={
        <Space>
          <Button onClick={close}>取消</Button>
          <Button
            type="primary"
            onClick={submit}
            loading={create.isPending}
            disabled={!selectedIssuer || !groupId}
            data-testid="create-project-submit"
          >
            创建并开始核查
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
            message="本机构已有该发行人的项目"
            description={
              error.existingProjectId ? (
                <Link to={`/projects/${error.existingProjectId}`} data-testid="existing-project-link">
                  打开已有项目
                </Link>
              ) : (
                "如需查看，请联系项目负责人把自己加入项目组。"
              )
            }
          />
        ) : null}
        <ProblemAlert error={isProjectExists ? undefined : create.error} />

        <div>
          <Typography.Text strong>1. 搜索发行人</Typography.Text>
          <Input.Search
            style={{ marginTop: 8 }}
            placeholder="搜索发行人名称"
            allowClear
            enterButton="搜索"
            loading={search.isFetching}
            onSearch={(value) => {
              setQ(value.trim());
              setSelectedIssuer(null);
            }}
          />
          {search.isFetching ? <Typography.Text type="secondary">搜索中…</Typography.Text> : null}
          {search.error ? <ProblemAlert error={search.error} /> : null}
          {search.data?.unavailable_exchanges?.length ? (
            <Alert
              type="warning"
              showIcon
              data-testid="issuer-search-partial"
              message="部分交易所暂时无法查询"
              description={`未能查询：${search.data.unavailable_exchanges.map((name) => name.toUpperCase()).join("、")}。结果可能不完整，请稍后重试。`}
              style={{ marginTop: 8 }}
            />
          ) : null}
          {search.data ? (
            <div data-testid="issuer-results" style={{ marginTop: 8, maxHeight: 260, overflow: "auto" }}>
              {search.data.items.length === 0 ? (
                <Typography.Text type="secondary">未找到匹配的 IPO 申请项目；目前此处不覆盖全部已上市公司。</Typography.Text>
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
                        borderBottom: "1px solid #f0f0f0",
                      }}
                    >
                      <div>
                        <Typography.Text strong>{item.name}</Typography.Text>
                        <div>
                          <Typography.Text type="secondary">
                            {item.exchange.toUpperCase()} · {item.external_ref} · 保荐机构：
                            {item.sponsor ?? "—"}
                          </Typography.Text>
                        </div>
                      </div>
                      <Space>
                        {selected ? <Tag color="blue">已选择</Tag> : null}
                        <Button
                          size="small"
                          type={selected ? "primary" : "default"}
                          data-testid={`issuer-choice-${item.external_ref}`}
                          onClick={() => {
                            setSelectedIssuer(item);
                            setTitle(item.name);
                          }}
                        >
                          选择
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
          <Typography.Text strong>2. 选择项目组</Typography.Text>
          <div style={{ marginTop: 8 }}>
            {groups.length === 0 ? (
              <Typography.Text type="secondary">当前用户没有可用的项目组</Typography.Text>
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
          <Typography.Text strong>3. 项目名称</Typography.Text>
          <Input
            style={{ marginTop: 8 }}
            data-testid="project-title-input"
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            placeholder="缺省使用发行人全称"
          />
        </div>
      </Space>
    </Modal>
  );
}

export default function ProjectsPage() {
  const navigate = useNavigate();
  const [creating, setCreating] = useState(false);

  const list = useQuery({
    queryKey: PROJECTS_QUERY_KEY,
    queryFn: async (): Promise<Schemas["ProjectPage"]> =>
      unwrap(await api.GET("/projects", { params: { query: {} } })),
  });

  const columns: TableProps<Schemas["Project"]>["columns"] = [
    {
      title: "项目",
      dataIndex: "title",
      render: (_, record) => <Link to={`/projects/${record.id}`}>{record.title}</Link>,
    },
    {
      title: "发行人编号",
      dataIndex: "external_ref",
      render: (value: string | null | undefined, record) =>
        value ?? <Typography.Text type="secondary">{record.issuer_key}</Typography.Text>,
    },
    {
      title: "状态",
      dataIndex: "status",
      render: (status: Schemas["Project"]["status"]) => <StatusTag status={status} />,
    },
    {
      title: "完整性",
      dataIndex: "completeness",
      render: (value: Schemas["Project"]["completeness"]) =>
        value === "complete" ? <Tag color="success">完整</Tag> : <Tag color="warning">不完整</Tag>,
    },
    {
      title: "更新时间",
      dataIndex: "updated_at",
      render: (value: string) => dayjs(value).format("YYYY-MM-DD HH:mm"),
    },
  ];

  return (
    <div data-testid="page-projects">
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Space style={{ width: "100%", justifyContent: "space-between" }}>
          <Typography.Title level={3} style={{ margin: 0 }}>
            项目列表
          </Typography.Title>
          <Button type="primary" data-testid="new-project-button" onClick={() => setCreating(true)}>
            新建项目
          </Button>
        </Space>

        <ProblemAlert error={list.error} />

        <Card>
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
