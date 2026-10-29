/** Page: project-overview — status, issues, tasks and review actions (plan.md T24). */
import { useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Empty,
  Input,
  List,
  Modal,
  Radio,
  Row,
  Select,
  Space,
  Statistic,
  Table,
  Tag,
  Timeline,
  Typography,
} from "antd";
import type { TableProps } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import dayjs from "dayjs";
import { useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { useMe } from "@/api/hooks";
import { DegradeBadge, ProblemAlert, StatusTag, statusLabel } from "@/components";

const ACTIVE_STATUSES = new Set<Schemas["ProjectStatus"]>([
  "ingesting",
  "parsing",
  "extracting",
  "enriching",
  "graphing",
  "ruling",
  "drafting",
]);

function problemOf(error: unknown): { code?: string; detail?: string } {
  if (typeof error !== "object" || error === null) return {};
  const value = error as { code?: unknown; detail?: unknown };
  return {
    code: typeof value.code === "string" ? value.code : undefined,
    detail: typeof value.detail === "string" ? value.detail : undefined,
  };
}

function remainingFrom(detail: string | undefined): number | null {
  if (!detail) return null;
  const match = detail.match(/\d+/);
  return match ? Number(match[0]) : null;
}

function TaskActions({
  task,
  onRetry,
  onSkip,
  retrying,
  testIdPrefix,
}: {
  task: Schemas["PipelineTask"];
  onRetry: (task: Schemas["PipelineTask"]) => void;
  onSkip: (task: Schemas["PipelineTask"]) => void;
  retrying: boolean;
  testIdPrefix: string;
}) {
  const actionable = task.status === "failed" || task.status === "dead";
  if (!actionable) return null;
  return (
    <Space size="small">
      <Button
        size="small"
        onClick={() => onRetry(task)}
        loading={retrying}
        data-testid={`${testIdPrefix}-retry-${task.id}`}
      >
        重试
      </Button>
      <Button
        size="small"
        danger
        onClick={() => onSkip(task)}
        data-testid={`${testIdPrefix}-skip-${task.id}`}
      >
        跳过
      </Button>
    </Space>
  );
}

function IssuesCard({
  issues,
  onRetry,
  onSkip,
  retryingTaskId,
}: {
  issues: Schemas["ProjectIssues"];
  onRetry: (task: Schemas["PipelineTask"]) => void;
  onSkip: (task: Schemas["PipelineTask"]) => void;
  retryingTaskId?: string;
}) {
  return (
    <Card title="数据完整性问题" data-testid="issues-card" style={{ marginTop: 16 }}>
      {issues.degrade_reasons.length > 0 ? (
        <div style={{ marginBottom: 12 }}>
          <DegradeBadge level={Math.max(...issues.degrade_reasons.map((reason) => reason.level))} reasons={issues.degrade_reasons} />
        </div>
      ) : null}

      <Typography.Title level={5}>缺失文件</Typography.Title>
      {issues.missing_documents.length === 0 ? (
        <Typography.Text type="secondary">无</Typography.Text>
      ) : (
        <List
          size="small"
          dataSource={issues.missing_documents}
          renderItem={(doc) => (
            <List.Item data-testid={`missing-document-${doc.title}`}>
              <Space direction="vertical" size={0}>
                <Typography.Text>{doc.title}</Typography.Text>
                <Typography.Text type="secondary">
                  第 {doc.run_no} 次运行 · {doc.reason}
                </Typography.Text>
              </Space>
            </List.Item>
          )}
        />
      )}

      <Typography.Title level={5} style={{ marginTop: 16 }}>
        失败任务
      </Typography.Title>
      {issues.failed_tasks.length === 0 ? (
        <Typography.Text type="secondary">无</Typography.Text>
      ) : (
        <List
          size="small"
          dataSource={issues.failed_tasks}
          renderItem={(task) => (
            <List.Item data-testid={`issue-task-${task.id}`}>
              <Space style={{ width: "100%", justifyContent: "space-between" }}>
                <Space direction="vertical" size={0}>
                  <Typography.Text>
                    {task.step} · {task.document?.title ?? task.task_key}
                  </Typography.Text>
                  <Typography.Text type="secondary">
                    {task.error_code ?? task.last_error ?? "未知错误"}
                  </Typography.Text>
                </Space>
                <TaskActions
                  task={task}
                  retrying={retryingTaskId === task.id}
                  onRetry={onRetry}
                  onSkip={onSkip}
                  testIdPrefix="issue"
                />
              </Space>
            </List.Item>
          )}
        />
      )}

      {issues.pages_needing_attention.length > 0 ? (
        <>
          <Typography.Title level={5} style={{ marginTop: 16 }}>
            需人工处理的页面
          </Typography.Title>
          <List
            size="small"
            dataSource={issues.pages_needing_attention}
            renderItem={(item) => (
              <List.Item>
                <Typography.Text>
                  {item.document.title} · {item.count} 页
                </Typography.Text>
              </List.Item>
            )}
          />
        </>
      ) : null}
    </Card>
  );
}

export default function ProjectOverviewPage() {
  const { id = "" } = useParams<{ id: string }>();
  const queryClient = useQueryClient();
  const me = useMe();
  const [skipTarget, setSkipTarget] = useState<Schemas["PipelineTask"] | null>(null);
  const [skipReason, setSkipReason] = useState("");
  const [memberUserId, setMemberUserId] = useState<string | undefined>(undefined);
  const [memberRole, setMemberRole] = useState<Schemas["MemberRole"]>("analyst");

  const project = useQuery({
    queryKey: ["project", id],
    queryFn: async (): Promise<Schemas["ProjectDetail"]> =>
      unwrap(await api.GET("/projects/{project_id}", { params: { path: { project_id: id } } })),
    enabled: id.length > 0,
    refetchInterval: (query) => {
      const data = query.state.data;
      return data && (ACTIVE_STATUSES.has(data.status) || data.status === "created") ? 3000 : false;
    },
  });

  const incomplete = project.data?.completeness === "incomplete";

  const issues = useQuery({
    queryKey: ["project", id, "issues"],
    queryFn: async (): Promise<Schemas["ProjectIssues"]> =>
      unwrap(await api.GET("/projects/{project_id}/issues", { params: { path: { project_id: id } } })),
    enabled: id.length > 0 && incomplete,
  });

  const tasks = useQuery({
    queryKey: ["project", id, "tasks"],
    queryFn: async (): Promise<Schemas["PipelineTask"][]> =>
      unwrap(await api.GET("/projects/{project_id}/tasks", { params: { path: { project_id: id } } })),
    enabled: id.length > 0,
  });

  const history = useQuery({
    queryKey: ["project", id, "history"],
    queryFn: async (): Promise<Schemas["StatusChange"][]> =>
      unwrap(await api.GET("/projects/{project_id}/history", { params: { path: { project_id: id } } })),
    enabled: id.length > 0,
  });

  const members = useQuery({
    queryKey: ["project", id, "members"],
    queryFn: async (): Promise<Schemas["ProjectMember"][]> =>
      unwrap(await api.GET("/projects/{project_id}/members", { params: { path: { project_id: id } } })),
    enabled: id.length > 0,
  });

  const orgUsers = useQuery({
    queryKey: ["org", "users"],
    queryFn: async (): Promise<Schemas["OrgUserPage"]> =>
      unwrap(await api.GET("/org/users", { params: { query: {} } })),
  });

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["project"] });
  };

  const startRun = useMutation({
    mutationFn: async (): Promise<Schemas["RunAccepted"]> =>
      unwrap(await api.POST("/projects/{project_id}/runs", { params: { path: { project_id: id } } })),
    onSuccess: refresh,
  });

  const cancelRun = useMutation({
    mutationFn: async (): Promise<Schemas["RunAccepted"]> =>
      unwrap(
        await api.POST("/projects/{project_id}/runs/current:cancel", {
          params: { path: { project_id: id } },
        }),
      ),
    onSuccess: refresh,
  });

  const completeReview = useMutation({
    mutationFn: async (): Promise<Schemas["RunAccepted"]> =>
      unwrap(
        await api.POST("/projects/{project_id}/review:complete", {
          params: { path: { project_id: id } },
        }),
      ),
    onSuccess: refresh,
  });

  const retryTask = useMutation({
    mutationFn: async (task: Schemas["PipelineTask"]): Promise<Schemas["PipelineTask"]> =>
      unwrap(
        await api.POST("/projects/{project_id}/tasks/{task_id}:retry", {
          params: { path: { project_id: id, task_id: task.id } },
        }),
      ),
    onSuccess: refresh,
  });

  const skipTask = useMutation({
    mutationFn: async ({
      task,
      reason,
    }: {
      task: Schemas["PipelineTask"];
      reason: string;
    }): Promise<Schemas["PipelineTask"]> =>
      unwrap(
        await api.POST("/projects/{project_id}/tasks/{task_id}:skip", {
          params: { path: { project_id: id, task_id: task.id } },
          body: { reason },
        }),
      ),
    onSuccess: () => {
      setSkipTarget(null);
      setSkipReason("");
      refresh();
    },
  });

  const addMember = useMutation({
    mutationFn: async ({
      userId,
      role,
    }: {
      userId: string;
      role: Schemas["MemberRole"];
    }): Promise<Schemas["ProjectMember"]> =>
      unwrap(
        await api.POST("/projects/{project_id}/members", {
          params: { path: { project_id: id } },
          body: { user_id: userId, member_role: role },
        }),
      ),
    onSuccess: () => {
      setMemberUserId(undefined);
      void queryClient.invalidateQueries({ queryKey: ["project", id, "members"] });
    },
  });

  const removeMember = useMutation({
    mutationFn: async (member: Schemas["ProjectMember"]): Promise<void> => {
      const result = await api.DELETE("/projects/{project_id}/members/{member_id}", {
        params: { path: { project_id: id, member_id: member.id } },
      });
      if (result.error !== undefined) throw result.error;
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["project", id, "members"] });
    },
  });

  const taskColumns: TableProps<Schemas["PipelineTask"]>["columns"] = [
    { title: "步骤", dataIndex: "step" },
    {
      title: "对象",
      dataIndex: "task_key",
      render: (_, task) => task.document?.title ?? task.task_key,
    },
    {
      title: "状态",
      dataIndex: "status",
      render: (status: Schemas["PipelineTask"]["status"]) => <StatusTag status={status} />,
    },
    { title: "尝试", dataIndex: "attempts" },
    {
      title: "错误",
      dataIndex: "last_error",
      render: (value: string | null | undefined, task) => value ?? task.error_code ?? "—",
    },
    {
      title: "",
      key: "actions",
      render: (_, task) => (
        <TaskActions
          task={task}
          retrying={retryTask.isPending && retryTask.variables?.id === task.id}
          onRetry={(target) => retryTask.mutate(target)}
          onSkip={(target) => {
            setSkipReason("");
            setSkipTarget(target);
          }}
          testIdPrefix="task"
        />
      ),
    },
  ];

  const running = project.data ? (
    ACTIVE_STATUSES.has(project.data.status) ||
    (project.data.status === "created" && project.data.current_run_no > 0 && !project.data.status_reason)
  ) : false;
  const isReviewer = me.data?.roles.includes("reviewer") ?? false;
  const completeError = problemOf(completeReview.error);
  const openFlagsRemain = completeError.code === "OPEN_FLAGS_REMAIN";
  const remaining = remainingFrom(completeError.detail);

  const counts = project.data?.counts;

  return (
    <div data-testid="page-project-overview">
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <ProblemAlert error={project.error} />

        <Card
          title={
            <Space>
              <span data-testid="project-title">{project.data?.title ?? "项目概览"}</span>
              {project.data ? <StatusTag status={project.data.status} /> : null}
            </Space>
          }
          extra={
            <Space wrap>
              <span data-testid="viewer-roles" hidden>
                {me.data?.roles.join(",") ?? ""}
              </span>
              <Button
                type="primary"
                data-testid="start-run"
                disabled={!project.data || running}
                loading={startRun.isPending}
                onClick={() => startRun.mutate()}
              >
                发起运行
              </Button>
              {running ? (
                <Button
                  danger
                  data-testid="cancel-run"
                  loading={cancelRun.isPending}
                  onClick={() => cancelRun.mutate()}
                >
                  取消运行
                </Button>
              ) : null}
              {isReviewer ? (
                <Button
                  data-testid="complete-review"
                  loading={completeReview.isPending}
                  onClick={() => completeReview.mutate()}
                >
                  复核完成
                </Button>
              ) : null}
            </Space>
          }
        >
          <ProblemAlert error={startRun.error ?? cancelRun.error} />
          {running ? <Alert type="info" showIcon message="项目正在自动处理，无需重复发起运行" style={{ marginBottom: 16 }} /> : null}
          {project.data ? (
            <>
              <Descriptions size="small" column={3}>
                <Descriptions.Item label="交易所">
                  {project.data.exchange?.toUpperCase() ?? "—"}
                </Descriptions.Item>
                <Descriptions.Item label="发行人编号">
                  {project.data.external_ref ?? "—"}
                </Descriptions.Item>
                <Descriptions.Item label="运行次数">{project.data.current_run_no}</Descriptions.Item>
                <Descriptions.Item label="完整性">
                  {running ? (
                    <Tag color="processing">处理中</Tag>
                  ) : project.data.completeness === "complete" ? (
                    <Tag color="success">完整</Tag>
                  ) : (
                    <Tag color="warning">不完整</Tag>
                  )}
                </Descriptions.Item>
                <Descriptions.Item label="创建时间">
                  {dayjs(project.data.created_at).format("YYYY-MM-DD HH:mm")}
                </Descriptions.Item>
                <Descriptions.Item label="更新时间">
                  {dayjs(project.data.updated_at).format("YYYY-MM-DD HH:mm")}
                </Descriptions.Item>
              </Descriptions>
              <div style={{ marginTop: 12 }}>
                <DegradeBadge
                  level={project.data.degraded_level}
                  reasons={issues.data?.degrade_reasons ?? []}
                />
              </div>
            </>
          ) : null}

          {openFlagsRemain ? (
            <Alert
              style={{ marginTop: 12 }}
              type="warning"
              showIcon
              data-testid="complete-review-error"
              message={
                remaining === null
                  ? "仍有核查提示未复核"
                  : `仍有 ${remaining} 条核查提示未复核，请先处理核查提示列表`
              }
              description={completeError.detail}
            />
          ) : (
            <ProblemAlert error={completeReview.error} />
          )}
        </Card>

        {incomplete ? (
          <Alert
            data-testid="incomplete-alert"
            type="warning"
            showIcon
            message="数据不完整"
            description="项目缺少部分文件或有失败任务，可以在下方重试或跳过。"
          />
        ) : null}

        {counts ? (
          <Card title="进度" data-testid="progress-card">
            <Row gutter={16}>
              <Col span={4}>
                <Statistic title="文档" value={counts.documents} />
              </Col>
              <Col span={4}>
                <Statistic title="已解析" value={counts.documents_parsed} />
              </Col>
              <Col span={4}>
                <Statistic title="已抽取" value={counts.documents_extracted} />
              </Col>
              <Col span={4}>
                <Statistic title="事实" value={counts.facts} />
              </Col>
              <Col span={4}>
                <Statistic title="核查提示" value={counts.flags_total} />
              </Col>
              <Col span={4}>
                <Statistic title="失败任务" value={counts.tasks_failed} />
              </Col>
            </Row>
          </Card>
        ) : null}

        {incomplete && issues.data ? (
          <IssuesCard
            issues={issues.data}
            retryingTaskId={retryTask.isPending ? retryTask.variables?.id : undefined}
            onRetry={(target) => retryTask.mutate(target)}
            onSkip={(target) => {
              setSkipReason("");
              setSkipTarget(target);
            }}
          />
        ) : null}
        <ProblemAlert error={issues.error} />

        <Card title="任务" data-testid="tasks-card">
          <ProblemAlert error={tasks.error} />
          <Table<Schemas["PipelineTask"]>
            rowKey="id"
            size="small"
            loading={tasks.isLoading}
            columns={taskColumns}
            dataSource={tasks.data ?? []}
            pagination={false}
            data-testid="tasks-table"
          />
          <ProblemAlert error={retryTask.error ?? skipTask.error} />
        </Card>

        <Card title="状态时间线" data-testid="timeline-card">
          <ProblemAlert error={history.error} />
          {history.data && history.data.length > 0 ? (
            <Timeline
              items={history.data.map((change) => ({
                key: `${change.created_at}-${change.to_status}`,
                color: change.to_status === "failed" ? "red" : "blue",
                children: (
                  <div>
                    <Typography.Text>
                      {statusLabel(change.from_status)} → {statusLabel(change.to_status)}
                    </Typography.Text>
                    <div>
                      <Typography.Text type="secondary">
                        {change.actor} · {dayjs(change.created_at).format("YYYY-MM-DD HH:mm")}
                        {change.reason ? ` · ${change.reason}` : ""}
                      </Typography.Text>
                    </div>
                  </div>
                ),
              }))}
            />
          ) : (
            <Empty description="暂无状态变更" />
          )}
        </Card>

        <Card title="成员" data-testid="members-card">
          <ProblemAlert error={members.error ?? addMember.error ?? removeMember.error} />
          <Table<Schemas["ProjectMember"]>
            rowKey="id"
            size="small"
            loading={members.isLoading}
            pagination={false}
            dataSource={members.data ?? []}
            columns={[
              { title: "姓名", dataIndex: "display_name" },
              {
                title: "角色",
                dataIndex: "member_role",
                render: (role: Schemas["MemberRole"]) =>
                  role === "reviewer" ? <Tag color="gold">复核人</Tag> : <Tag>分析师</Tag>,
              },
              {
                title: "",
                key: "actions",
                render: (_, member) => (
                  <Button
                    size="small"
                    danger
                    data-testid={`remove-member-${member.id}`}
                    onClick={() => removeMember.mutate(member)}
                  >
                    移除
                  </Button>
                ),
              },
            ]}
          />
          <Space wrap style={{ marginTop: 12 }}>
            <Select
              style={{ minWidth: 220 }}
              placeholder="选择本机构用户"
              data-testid="member-user-select"
              value={memberUserId}
              onChange={(value: string) => setMemberUserId(value)}
              options={(orgUsers.data?.items ?? []).map((user) => ({
                value: user.user_id,
                label: `${user.display_name}（${user.email}）`,
              }))}
            />
            <Radio.Group value={memberRole} onChange={(event) => setMemberRole(event.target.value as Schemas["MemberRole"])}>
              <Radio.Button value="analyst">分析师</Radio.Button>
              <Radio.Button value="reviewer">复核人</Radio.Button>
            </Radio.Group>
            <Button
              data-testid="add-member"
              disabled={!memberUserId}
              loading={addMember.isPending}
              onClick={() => {
                if (memberUserId) addMember.mutate({ userId: memberUserId, role: memberRole });
              }}
            >
              添加成员
            </Button>
          </Space>
        </Card>
      </Space>

      <Modal
        title="跳过失败任务"
        open={skipTarget !== null}
        onCancel={() => setSkipTarget(null)}
        okText="确认跳过"
        okButtonProps={{ disabled: skipReason.trim().length === 0, loading: skipTask.isPending }}
        onOk={() => {
          if (skipTarget && skipReason.trim().length > 0) {
            skipTask.mutate({ task: skipTarget, reason: skipReason.trim() });
          }
        }}
      >
        <Typography.Paragraph type="secondary">
          跳过后该任务的数据缺口会保留在 issues 中，项目完整性仍为不完整。
        </Typography.Paragraph>
        <Input.TextArea
          data-testid="skip-reason"
          placeholder="填写跳过理由"
          value={skipReason}
          onChange={(event) => setSkipReason(event.target.value)}
          autoSize={{ minRows: 2, maxRows: 4 }}
        />
      </Modal>
    </div>
  );
}
