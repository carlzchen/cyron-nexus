/**
 * Page: settings — organisation policy and the read-only audit log (task T48).
 *
 * Only `org_admin` may see this page. The cloud-LLM switch is guarded by an
 * explicit second confirmation because enabling it sends private excerpts off
 * the machine, and every save requires a change reason that the gateway writes
 * to the audit log.
 */
import { useEffect, useRef, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Input,
  Modal,
  Result,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Typography,
} from "antd";
import type { TableProps } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import dayjs from "dayjs";
import { api, unwrap, type Schemas } from "@/api/client";
import { useMe } from "@/api/hooks";
import { ProblemAlert } from "@/components";
import {
  parseThresholdOverrides,
  problemCode,
  RETENTION_MAX_DAYS,
  RETENTION_MIN_DAYS,
  toIsoDateTime,
  validateRetentionDays,
} from "./format";

const SETTINGS_QUERY_KEY = ["org-settings"] as const;
const AUDIT_QUERY_KEY = ["audit-logs"] as const;
const AUDIT_PAGE_SIZE = 20;

type AuditResult = Schemas["AuditLog"]["result"];

const RESULT_META: Record<AuditResult, { label: string; color: string }> = {
  ok: { label: "成功", color: "green" },
  denied: { label: "拒绝", color: "red" },
  error: { label: "错误", color: "orange" },
};

const AUDIT_COLUMNS: TableProps<Schemas["AuditLog"]>["columns"] = [
  {
    title: "时间",
    dataIndex: "created_at",
    width: 180,
    render: (value: string) => (
      <span data-testid="audit-time">{dayjs(value).format("YYYY-MM-DD HH:mm:ss")}</span>
    ),
  },
  { title: "操作人", dataIndex: "actor", width: 160 },
  {
    title: "动作",
    dataIndex: "action",
    render: (value: string) => <Typography.Text data-testid="audit-action">{value}</Typography.Text>,
  },
  {
    title: "结果",
    dataIndex: "result",
    width: 100,
    render: (value: AuditResult) => (
      <Tag data-testid={`audit-result-${value}`} color={RESULT_META[value]?.color ?? "default"}>
        {RESULT_META[value]?.label ?? value}
      </Tag>
    ),
  },
  {
    title: "trace_id",
    dataIndex: "trace_id",
    render: (value: string | null) =>
      value === null || value === "" ? (
        <Typography.Text type="secondary">—</Typography.Text>
      ) : (
        <Typography.Text code>{value}</Typography.Text>
      ),
  },
];

function ForbiddenPage() {
  return (
    <div data-testid="settings-forbidden" style={{ maxWidth: 720, margin: "0 auto" }}>
      <Result
        status="403"
        title="403 无权限"
        subTitle="只有机构管理员（org_admin）可以查看机构设置与审计日志。"
      />
      <div style={{ textAlign: "center" }}>
        <Typography.Text data-testid="settings-forbidden-code" code>
          FORBIDDEN
        </Typography.Text>
      </div>
    </div>
  );
}

/** Page entry point: role gate before any settings/audit request is issued. */
export default function SettingsPage() {
  const me = useMe();

  if (me.isPending) {
    return (
      <div data-testid="settings-loading">
        <Spin /> <Typography.Text type="secondary">加载用户信息…</Typography.Text>
      </div>
    );
  }

  if (me.isError) {
    return (
      <div data-testid="page-settings" style={{ maxWidth: 1100, margin: "0 auto" }}>
        <ProblemAlert error={me.error} />
      </div>
    );
  }

  if (!me.data || !me.data.roles.includes("org_admin")) return <ForbiddenPage />;

  return <AdminSettingsPage />;
}

function AdminSettingsPage() {
  const settingsQuery = useQuery({
    queryKey: SETTINGS_QUERY_KEY,
    queryFn: async (): Promise<Schemas["OrgSettings"]> =>
      unwrap(await api.GET("/org/settings")),
  });

  // The API is the ultimate authority: a stale org_admin role in /me still gets
  // the 403 page instead of an error alert.
  if (settingsQuery.isError && problemCode(settingsQuery.error) === "FORBIDDEN") {
    return <ForbiddenPage />;
  }

  return (
    <div data-testid="page-settings" style={{ maxWidth: 1100, margin: "0 auto" }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div>
          <Typography.Title level={3} style={{ marginBottom: 4 }}>
            机构设置
          </Typography.Title>
          <Typography.Text type="secondary">
            管理本机构的私有资料策略、规则阈值与审计日志。所有变更都需要填写理由。
          </Typography.Text>
        </div>

        {settingsQuery.isPending ? (
          <div data-testid="settings-data-loading">
            <Spin /> <Typography.Text type="secondary">加载机构策略…</Typography.Text>
          </div>
        ) : null}

        {settingsQuery.isError ? <ProblemAlert error={settingsQuery.error} /> : null}

        {settingsQuery.isSuccess ? <PolicyForm settings={settingsQuery.data} /> : null}

        <AuditLogSection />
      </Space>
    </div>
  );
}

function PolicyForm({ settings }: { settings: Schemas["OrgSettings"] }) {
  const queryClient = useQueryClient();
  const [allowCloud, setAllowCloud] = useState(settings.allow_cloud_llm_for_private);
  const [retention, setRetention] = useState(String(settings.private_retention_days));
  const [thresholdText, setThresholdText] = useState(
    () => JSON.stringify(settings.rule_threshold_overrides, null, 2) ?? "{}",
  );
  const [reason, setReason] = useState("");
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [reasonError, setReasonError] = useState<string | null>(null);
  const [retentionError, setRetentionError] = useState<string | null>(null);
  const [thresholdError, setThresholdError] = useState<string | null>(null);

  // Re-sync after a successful PATCH (the server may normalise the payload)
  // without clobbering edits made while a background refetch is in flight.
  const lastServerUpdatedAt = useRef(settings.updated_at);
  useEffect(() => {
    if (lastServerUpdatedAt.current === settings.updated_at) return;
    lastServerUpdatedAt.current = settings.updated_at;
    setAllowCloud(settings.allow_cloud_llm_for_private);
    setRetention(String(settings.private_retention_days));
    setThresholdText(JSON.stringify(settings.rule_threshold_overrides, null, 2) ?? "{}");
  }, [settings]);

  const save = useMutation({
    mutationFn: async (body: Schemas["OrgSettingsUpdate"]): Promise<Schemas["OrgSettings"]> =>
      unwrap(await api.PATCH("/org/settings", { body })),
    onSuccess: async (updated) => {
      queryClient.setQueryData(SETTINGS_QUERY_KEY, updated);
      await queryClient.invalidateQueries({ queryKey: AUDIT_QUERY_KEY });
    },
  });

  const onCloudChange = (next: boolean) => {
    if (next) {
      setConfirmOpen(true);
      return;
    }
    setAllowCloud(false);
  };

  const confirmCloud = () => {
    setAllowCloud(true);
    setConfirmOpen(false);
  };

  const submit = () => {
    setReasonError(null);
    setRetentionError(null);
    setThresholdError(null);

    const parsedRetention = validateRetentionDays(retention);
    const parsedThreshold = parseThresholdOverrides(thresholdText);
    const trimmedReason = reason.trim();
    let invalid = false;

    if (!parsedRetention.ok) {
      setRetentionError(parsedRetention.message);
      invalid = true;
    }
    if (!parsedThreshold.ok) {
      setThresholdError(parsedThreshold.message);
      invalid = true;
    }
    if (trimmedReason === "") {
      setReasonError("请填写变更理由（会写入审计日志）");
      invalid = true;
    }
    if (invalid || !parsedRetention.ok || !parsedThreshold.ok) return;

    save.mutate({
      allow_cloud_llm_for_private: allowCloud,
      private_retention_days: parsedRetention.value,
      rule_threshold_overrides: parsedThreshold.value,
      reason: trimmedReason,
    });
  };

  return (
    <div data-testid="settings-form">
      <Card size="small" title="机构策略">
        <Space direction="vertical" size="large" style={{ width: "100%" }}>
          <div>
            <Space align="center" size="middle">
              <Typography.Text strong>允许私有资料使用云端模型</Typography.Text>
              <Switch
                data-testid="cloud-toggle"
                aria-label="允许私有资料使用云端模型"
                checked={allowCloud}
                onChange={onCloudChange}
              />
              <Tag color={allowCloud ? "red" : "green"}>{allowCloud ? "已开启" : "已关闭（推荐）"}</Tag>
            </Space>
            <div style={{ marginTop: 4 }}>
              <Typography.Text type="secondary">
                关闭时私有资料片段只会路由到本机模型；开启后才会发送给云端模型厂商。
              </Typography.Text>
            </div>
          </div>

          <Alert
            data-testid="cloud-risk-warning"
            type="warning"
            showIcon
            message="开启云端模型会让数据离开本机"
            description="私有资料包含未公开的申报底稿与客户资料。开启此开关前必须获得机构合规批准；每次开关变更都会写入审计日志。"
          />

          <div>
            <Typography.Text strong>私有资料保留期（天）</Typography.Text>
            <div style={{ marginTop: 4 }}>
              <Input
                data-testid="retention-input"
                aria-label="私有资料保留期（天）"
                type="number"
                min={RETENTION_MIN_DAYS}
                max={RETENTION_MAX_DAYS}
                value={retention}
                onChange={(event) => setRetention(event.target.value)}
                style={{ width: 180 }}
              />
              <Typography.Text type="secondary" style={{ marginLeft: 8 }}>
                允许 {RETENTION_MIN_DAYS}–{RETENTION_MAX_DAYS} 天，到期后物理删除私有资料。
              </Typography.Text>
            </div>
            {retentionError !== null ? (
              <Alert
                data-testid="retention-error"
                type="error"
                showIcon
                message={retentionError}
                style={{ marginTop: 8 }}
              />
            ) : null}
          </div>

          <div>
            <Typography.Text strong>规则阈值覆盖（JSON）</Typography.Text>
            <div style={{ marginTop: 4 }}>
              <Typography.Text type="secondary">
                结构：
                <Typography.Text code>{'{"CN-01": {"min_ratio": "0.05"}}'}</Typography.Text>
                ；参数值必须是字符串，保存前会做格式与结构校验。
              </Typography.Text>
            </div>
            <Input.TextArea
              data-testid="threshold-editor"
              aria-label="规则阈值覆盖 JSON"
              value={thresholdText}
              onChange={(event) => setThresholdText(event.target.value)}
              rows={8}
              spellCheck={false}
              style={{ marginTop: 8, fontFamily: "monospace" }}
            />
            {thresholdError !== null ? (
              <Alert
                data-testid="threshold-error"
                type="error"
                showIcon
                message="阈值覆盖校验失败"
                description={thresholdError}
                style={{ marginTop: 8 }}
              />
            ) : null}
          </div>

          <div>
            <Typography.Text strong>变更理由</Typography.Text>
            <Input.TextArea
              data-testid="change-reason"
              aria-label="变更理由"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              rows={3}
              maxLength={1000}
              showCount
              placeholder="说明为什么修改机构策略（必填，写入审计日志）"
              style={{ marginTop: 8 }}
            />
            {reasonError !== null ? (
              <Alert
                data-testid="reason-error"
                type="error"
                showIcon
                message={reasonError}
                style={{ marginTop: 8 }}
              />
            ) : null}
          </div>

          {save.isError ? <ProblemAlert error={save.error} /> : null}
          {save.isSuccess ? (
            <Alert data-testid="settings-save-success" type="success" showIcon message="机构策略已保存" />
          ) : null}

          <Button
            type="primary"
            data-testid="settings-save"
            loading={save.isPending}
            onClick={submit}
          >
            保存变更
          </Button>
        </Space>
      </Card>

      <Modal
        open={confirmOpen}
        title="允许私有资料使用云端模型？"
        destroyOnHidden
        onCancel={() => setConfirmOpen(false)}
        footer={
          <Space>
            <Button data-testid="cloud-confirm-cancel" onClick={() => setConfirmOpen(false)}>
              取消
            </Button>
            <Button data-testid="cloud-confirm-ok" danger onClick={confirmCloud}>
              我已知悉，确认开启
            </Button>
          </Space>
        }
      >
        <Alert
          type="error"
          showIcon
          message="数据会离开本机"
          description="开启后，私有资料片段会发送到云端模型厂商的服务器，无法再撤回已发送的内容。请确认已获得机构合规批准。"
        />
      </Modal>
    </div>
  );
}

type AuditFilters = {
  action: string;
  result: "" | AuditResult;
  from: string;
  to: string;
};

const EMPTY_FILTERS: AuditFilters = { action: "", result: "", from: "", to: "" };

function AuditLogSection() {
  const [actionDraft, setActionDraft] = useState("");
  const [resultDraft, setResultDraft] = useState<"" | AuditResult>("");
  const [fromDraft, setFromDraft] = useState("");
  const [toDraft, setToDraft] = useState("");
  const [applied, setApplied] = useState<AuditFilters>(EMPTY_FILTERS);
  const [page, setPage] = useState(1);

  const fromTime = toIsoDateTime(applied.from);
  const toTime = toIsoDateTime(applied.to);

  const auditQuery = useQuery({
    queryKey: [...AUDIT_QUERY_KEY, applied, page, AUDIT_PAGE_SIZE],
    queryFn: async (): Promise<Schemas["AuditLogPage"]> => {
      const query: {
        action?: string;
        result?: AuditResult;
        from_time?: string;
        to_time?: string;
        page: number;
        size: number;
      } = { page, size: AUDIT_PAGE_SIZE };
      if (applied.action !== "") query.action = applied.action;
      if (applied.result !== "") query.result = applied.result;
      if (fromTime !== undefined) query.from_time = fromTime;
      if (toTime !== undefined) query.to_time = toTime;
      return unwrap(await api.GET("/org/audit-logs", { params: { query } }));
    },
  });

  const applyFilters = () => {
    setApplied({
      action: actionDraft.trim(),
      result: resultDraft,
      from: fromDraft,
      to: toDraft,
    });
    setPage(1);
  };

  const resetFilters = () => {
    setActionDraft("");
    setResultDraft("");
    setFromDraft("");
    setToDraft("");
    setApplied(EMPTY_FILTERS);
    setPage(1);
  };

  const total = auditQuery.data?.total ?? 0;

  return (
    <Card
      data-testid="settings-audit-section"
      size="small"
      title="审计日志"
      extra={
        <Space>
          <Typography.Text data-testid="audit-total" type="secondary">
            共 {total} 条
          </Typography.Text>
          <Tag color="default">只读</Tag>
        </Space>
      }
    >
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Alert
          data-testid="audit-readonly"
          type="info"
          showIcon
          message="审计日志只读，不可编辑、不可删除。"
          description="系统按 created_at 倒序保存关键操作，任何用户都没有删除入口。"
        />

        <Space wrap size="middle" align="end">
          <label style={{ display: "block" }}>
            <Typography.Text>动作</Typography.Text>
            <Input
              data-testid="audit-action-filter"
              aria-label="按动作筛选"
              value={actionDraft}
              onChange={(event) => setActionDraft(event.target.value)}
              placeholder="例如 allow_cloud_llm_for_private"
              style={{ display: "block", width: 300, marginTop: 4 }}
            />
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>结果</Typography.Text>
            <select
              data-testid="audit-result-filter"
              aria-label="按结果筛选"
              value={resultDraft}
              onChange={(event) => setResultDraft(event.target.value as "" | AuditResult)}
              style={{ display: "block", width: 150, marginTop: 4, padding: "4px 8px" }}
            >
              <option value="">全部结果</option>
              <option value="ok">成功</option>
              <option value="denied">拒绝</option>
              <option value="error">错误</option>
            </select>
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>开始时间</Typography.Text>
            <Input
              data-testid="audit-from-filter"
              aria-label="开始时间"
              type="datetime-local"
              value={fromDraft}
              onChange={(event) => setFromDraft(event.target.value)}
              style={{ display: "block", width: 220, marginTop: 4 }}
            />
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>结束时间</Typography.Text>
            <Input
              data-testid="audit-to-filter"
              aria-label="结束时间"
              type="datetime-local"
              value={toDraft}
              onChange={(event) => setToDraft(event.target.value)}
              style={{ display: "block", width: 220, marginTop: 4 }}
            />
          </label>

          <Space>
            <Button data-testid="audit-filter-apply" onClick={applyFilters}>
              筛选
            </Button>
            <Button data-testid="audit-filter-reset" onClick={resetFilters}>
              重置
            </Button>
          </Space>
        </Space>

        {auditQuery.isError ? <ProblemAlert error={auditQuery.error} /> : null}

        <Table<Schemas["AuditLog"]>
          data-testid="audit-table"
          rowKey="id"
          size="small"
          columns={AUDIT_COLUMNS}
          dataSource={auditQuery.data?.items ?? []}
          loading={auditQuery.isPending || auditQuery.isFetching}
          locale={{ emptyText: "暂无审计日志" }}
          pagination={{
            current: page,
            pageSize: AUDIT_PAGE_SIZE,
            total,
            showSizeChanger: false,
            onChange: (nextPage) => setPage(nextPage),
          }}
        />
      </Space>
    </Card>
  );
}
