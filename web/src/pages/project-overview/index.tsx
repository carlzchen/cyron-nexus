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
import { DegradeBadge, ProblemAlert, StatusTag } from "@/components";
import { hasMessage, useI18n } from "@/i18n";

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
  const { t } = useI18n();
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
        {t("overview.retry")}
      </Button>
      <Button
        size="small"
        danger
        onClick={() => onSkip(task)}
        data-testid={`${testIdPrefix}-skip-${task.id}`}
      >
        {t("overview.skip")}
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
  const { t } = useI18n();
  return (
    <Card title={t("overview.issues_title")} data-testid="issues-card" style={{ marginTop: 16 }}>
      {issues.degrade_reasons.length > 0 ? (
        <div style={{ marginBottom: 12 }}>
          <DegradeBadge level={Math.max(...issues.degrade_reasons.map((reason) => reason.level))} reasons={issues.degrade_reasons} />
        </div>
      ) : null}

      <Typography.Title level={5}>{t("overview.missing_documents")}</Typography.Title>
      {issues.missing_documents.length === 0 ? (
        <Typography.Text type="secondary">{t("overview.none")}</Typography.Text>
      ) : (
        <List
          size="small"
          dataSource={issues.missing_documents}
          renderItem={(doc) => (
            <List.Item data-testid={`missing-document-${doc.title}`}>
              <Space direction="vertical" size={0}>
                <Typography.Text>{doc.title}</Typography.Text>
                <Typography.Text type="secondary">
                  {t("overview.missing_document_meta", { run: doc.run_no, reason: doc.reason })}
                </Typography.Text>
              </Space>
            </List.Item>
          )}
        />
      )}

      <Typography.Title level={5} style={{ marginTop: 16 }}>
        {t("overview.failed_tasks")}
      </Typography.Title>
      {issues.failed_tasks.length === 0 ? (
        <Typography.Text type="secondary">{t("overview.none")}</Typography.Text>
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
                    {task.error_code ?? task.last_error ?? t("overview.unknown_error")}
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
            {t("overview.pages_attention")}
          </Typography.Title>
          <List
            size="small"
            dataSource={issues.pages_needing_attention}
            renderItem={(item) => (
              <List.Item>
                <Typography.Text>
                  {t("overview.pages_attention_item", {
                    title: item.document.title,
                    count: item.count,
                  })}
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
  const { t } = useI18n();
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
    { title: t("overview.col_step"), dataIndex: "step" },
    {
      title: t("overview.col_target"),
      dataIndex: "task_key",
      render: (_, task) => task.document?.title ?? task.task_key,
    },
    {
      title: t("overview.col_status"),
      dataIndex: "status",
      render: (status: Schemas["PipelineTask"]["status"]) => <StatusTag status={status} />,
    },
    { title: t("overview.col_attempts"), dataIndex: "attempts" },
    {
      title: t("overview.col_error"),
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
  const statusText = (status: string): string => {
    const key = `status.${status}`;
    return hasMessage(key) ? t(key) : status;
  };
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
              <span data-testid="project-title">{project.data?.title ?? t("overview.title")}</span>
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
                {t("overview.start_run")}
              </Button>
              {running ? (
                <Button
                  danger
                  data-testid="cancel-run"
                  loading={cancelRun.isPending}
                  onClick={() => cancelRun.mutate()}
                >
                  {t("overview.cancel_run")}
                </Button>
              ) : null}
              {isReviewer ? (
                <Button
                  data-testid="complete-review"
                  loading={completeReview.isPending}
                  onClick={() => completeReview.mutate()}
                >
                  {t("overview.complete_review")}
                </Button>
              ) : null}
            </Space>
          }
        >
          <ProblemAlert error={startRun.error ?? cancelRun.error} />
          {running ? <Alert type="info" showIcon message={t("overview.running_hint")} style={{ marginBottom: 16 }} /> : null}
          {project.data ? (
            <>
              <Descriptions size="small" column={3}>
                <Descriptions.Item label={t("overview.field_exchange")}>
                  {project.data.exchange?.toUpperCase() ?? "—"}
                </Descriptions.Item>
                <Descriptions.Item label={t("overview.field_issuer_ref")}>
                  {project.data.external_ref ?? "—"}
                </Descriptions.Item>
                <Descriptions.Item label={t("overview.field_run_no")}>
                  {project.data.current_run_no}
                </Descriptions.Item>
                <Descriptions.Item label={t("overview.field_completeness")}>
                  {running ? (
                    <Tag color="processing">{t("overview.processing")}</Tag>
                  ) : project.data.completeness === "complete" ? (
                    <Tag color="success">{t("overview.complete")}</Tag>
                  ) : (
                    <Tag color="warning">{t("overview.incomplete")}</Tag>
                  )}
                </Descriptions.Item>
                <Descriptions.Item label={t("overview.field_created_at")}>
                  {dayjs(project.data.created_at).format("YYYY-MM-DD HH:mm")}
                </Descriptions.Item>
                <Descriptions.Item label={t("overview.field_updated_at")}>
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
                  ? t("overview.flags_remaining")
                  : t("overview.flags_remaining_count", { count: remaining })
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
            message={t("overview.incomplete_alert")}
            description={t("overview.incomplete_alert_desc")}
          />
        ) : null}

        {counts ? (
          <Card title={t("overview.progress")} data-testid="progress-card">
            <Row gutter={16}>
              <Col span={4}>
                <Statistic title={t("overview.stat_documents")} value={counts.documents} />
              </Col>
              <Col span={4}>
                <Statistic title={t("overview.stat_parsed")} value={counts.documents_parsed} />
              </Col>
              <Col span={4}>
                <Statistic title={t("overview.stat_extracted")} value={counts.documents_extracted} />
              </Col>
              <Col span={4}>
                <Statistic title={t("overview.stat_facts")} value={counts.facts} />
              </Col>
              <Col span={4}>
                <Statistic title={t("overview.stat_flags")} value={counts.flags_total} />
              </Col>
              <Col span={4}>
                <Statistic title={t("overview.failed_tasks")} value={counts.tasks_failed} />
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

        <Card title={t("overview.tasks")} data-testid="tasks-card">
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

        <Card title={t("overview.timeline")} data-testid="timeline-card">
          <ProblemAlert error={history.error} />
          {history.data && history.data.length > 0 ? (
            <Timeline
              items={history.data.map((change) => ({
                key: `${change.created_at}-${change.to_status}`,
                color: change.to_status === "failed" ? "red" : "blue",
                children: (
                  <div>
                    <Typography.Text>
                      {statusText(change.from_status)} → {statusText(change.to_status)}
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
            <Empty description={t("overview.no_history")} />
          )}
        </Card>

        <Card title={t("overview.members")} data-testid="members-card">
          <ProblemAlert error={members.error ?? addMember.error ?? removeMember.error} />
          <Table<Schemas["ProjectMember"]>
            rowKey="id"
            size="small"
            loading={members.isLoading}
            pagination={false}
            dataSource={members.data ?? []}
            columns={[
              { title: t("overview.col_name"), dataIndex: "display_name" },
              {
                title: t("overview.col_role"),
                dataIndex: "member_role",
                render: (role: Schemas["MemberRole"]) =>
                  role === "reviewer" ? (
                    <Tag color="gold">{t("overview.reviewer")}</Tag>
                  ) : (
                    <Tag>{t("overview.analyst")}</Tag>
                  ),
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
                    {t("overview.remove")}
                  </Button>
                ),
              },
            ]}
          />
          <Space wrap style={{ marginTop: 12 }}>
            <Select
              style={{ minWidth: 220 }}
              placeholder={t("overview.member_placeholder")}
              data-testid="member-user-select"
              value={memberUserId}
              onChange={(value: string) => setMemberUserId(value)}
              options={(orgUsers.data?.items ?? []).map((user) => ({
                value: user.user_id,
                label: t("overview.member_option", {
                  name: user.display_name,
                  email: user.email,
                }),
              }))}
            />
            <Radio.Group value={memberRole} onChange={(event) => setMemberRole(event.target.value as Schemas["MemberRole"])}>
              <Radio.Button value="analyst">{t("overview.analyst")}</Radio.Button>
              <Radio.Button value="reviewer">{t("overview.reviewer")}</Radio.Button>
            </Radio.Group>
            <Button
              data-testid="add-member"
              disabled={!memberUserId}
              loading={addMember.isPending}
              onClick={() => {
                if (memberUserId) addMember.mutate({ userId: memberUserId, role: memberRole });
              }}
            >
              {t("overview.add_member")}
            </Button>
          </Space>
        </Card>
      </Space>

      <Modal
        title={t("overview.skip_title")}
        open={skipTarget !== null}
        onCancel={() => setSkipTarget(null)}
        okText={t("overview.skip_confirm")}
        okButtonProps={{ disabled: skipReason.trim().length === 0, loading: skipTask.isPending }}
        onOk={() => {
          if (skipTarget && skipReason.trim().length > 0) {
            skipTask.mutate({ task: skipTarget, reason: skipReason.trim() });
          }
        }}
      >
        <Typography.Paragraph type="secondary">
          {t("overview.skip_hint")}
        </Typography.Paragraph>
        <Input.TextArea
          data-testid="skip-reason"
          placeholder={t("overview.skip_reason_placeholder")}
          value={skipReason}
          onChange={(event) => setSkipReason(event.target.value)}
          autoSize={{ minRows: 2, maxRows: 4 }}
        />
      </Modal>
    </div>
  );
}
