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
import { useI18n } from "@/i18n";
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

const RESULT_META: Record<AuditResult, { labelKey: string; color: string }> = {
  ok: { labelKey: "settings.audit_result_ok", color: "green" },
  denied: { labelKey: "settings.audit_result_denied", color: "red" },
  error: { labelKey: "settings.audit_result_error", color: "orange" },
};

/** Column headers are UI copy, so the table is built per render with the active translator. */
function auditColumns(t: ReturnType<typeof useI18n>["t"]): TableProps<Schemas["AuditLog"]>["columns"] {
  return [
    {
      title: t("settings.col_time"),
      dataIndex: "created_at",
      width: 180,
      render: (value: string) => (
        <span data-testid="audit-time">{dayjs(value).format("YYYY-MM-DD HH:mm:ss")}</span>
      ),
    },
    { title: t("settings.col_actor"), dataIndex: "actor", width: 160 },
    {
      title: t("settings.col_action"),
      dataIndex: "action",
      render: (value: string) => (
        <Typography.Text data-testid="audit-action">{value}</Typography.Text>
      ),
    },
    {
      title: t("settings.col_result"),
      dataIndex: "result",
      width: 100,
      render: (value: AuditResult) => {
        const meta = RESULT_META[value];
        return (
          <Tag data-testid={`audit-result-${value}`} color={meta?.color ?? "default"}>
            {meta ? t(meta.labelKey) : value}
          </Tag>
        );
      },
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
}

function ForbiddenPage() {
  const { t } = useI18n();
  return (
    <div data-testid="settings-forbidden" style={{ maxWidth: 720, margin: "0 auto" }}>
      <Result
        status="403"
        title={t("settings.forbidden_title")}
        subTitle={t("settings.forbidden_subtitle")}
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
  const { t } = useI18n();
  const me = useMe();

  if (me.isPending) {
    return (
      <div data-testid="settings-loading">
        <Spin /> <Typography.Text type="secondary">{t("settings.loading_user")}</Typography.Text>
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
  const { t } = useI18n();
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
            {t("settings.title")}
          </Typography.Title>
          <Typography.Text type="secondary">{t("settings.subtitle")}</Typography.Text>
        </div>

        {settingsQuery.isPending ? (
          <div data-testid="settings-data-loading">
            <Spin /> <Typography.Text type="secondary">{t("settings.loading_policy")}</Typography.Text>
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
  const { t, locale } = useI18n();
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

    const parsedRetention = validateRetentionDays(retention, locale);
    const parsedThreshold = parseThresholdOverrides(thresholdText, locale);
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
      setReasonError(t("settings.reason_required"));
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
      <Card size="small" title={t("settings.policy_card")}>
        <Space direction="vertical" size="large" style={{ width: "100%" }}>
          <div>
            <Space align="center" size="middle">
              <Typography.Text strong>{t("settings.cloud_label")}</Typography.Text>
              <Switch
                data-testid="cloud-toggle"
                aria-label={t("settings.cloud_label")}
                checked={allowCloud}
                onChange={onCloudChange}
              />
              <Tag color={allowCloud ? "red" : "green"}>
                {allowCloud ? t("settings.cloud_on") : t("settings.cloud_off")}
              </Tag>
            </Space>
            <div style={{ marginTop: 4 }}>
              <Typography.Text type="secondary">{t("settings.cloud_hint")}</Typography.Text>
            </div>
          </div>

          <Alert
            data-testid="cloud-risk-warning"
            type="warning"
            showIcon
            message={t("settings.cloud_warning_title")}
            description={t("settings.cloud_warning_desc")}
          />

          <div>
            <Typography.Text strong>{t("settings.retention_label")}</Typography.Text>
            <div style={{ marginTop: 4 }}>
              <Input
                data-testid="retention-input"
                aria-label={t("settings.retention_label")}
                type="number"
                min={RETENTION_MIN_DAYS}
                max={RETENTION_MAX_DAYS}
                value={retention}
                onChange={(event) => setRetention(event.target.value)}
                style={{ width: 180 }}
              />
              <Typography.Text type="secondary" style={{ marginLeft: 8 }}>
                {t("settings.retention_hint", {
                  min: RETENTION_MIN_DAYS,
                  max: RETENTION_MAX_DAYS,
                })}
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
            <Typography.Text strong>{t("settings.threshold_label")}</Typography.Text>
            <div style={{ marginTop: 4 }}>
              <Typography.Text type="secondary">
                {t("settings.threshold_hint_prefix")}
                <Typography.Text code>{'{"CN-01": {"min_ratio": "0.05"}}'}</Typography.Text>
                {t("settings.threshold_hint_suffix")}
              </Typography.Text>
            </div>
            <Input.TextArea
              data-testid="threshold-editor"
              aria-label={t("settings.threshold_aria")}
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
                message={t("settings.threshold_error_title")}
                description={thresholdError}
                style={{ marginTop: 8 }}
              />
            ) : null}
          </div>

          <div>
            <Typography.Text strong>{t("settings.reason_label")}</Typography.Text>
            <Input.TextArea
              data-testid="change-reason"
              aria-label={t("settings.reason_label")}
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              rows={3}
              maxLength={1000}
              showCount
              placeholder={t("settings.reason_placeholder")}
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
            <Alert
              data-testid="settings-save-success"
              type="success"
              showIcon
              message={t("settings.save_success")}
            />
          ) : null}

          <Button
            type="primary"
            data-testid="settings-save"
            loading={save.isPending}
            onClick={submit}
          >
            {t("settings.save")}
          </Button>
        </Space>
      </Card>

      <Modal
        open={confirmOpen}
        title={t("settings.confirm_title")}
        destroyOnHidden
        onCancel={() => setConfirmOpen(false)}
        footer={
          <Space>
            <Button data-testid="cloud-confirm-cancel" onClick={() => setConfirmOpen(false)}>
              {t("settings.cancel")}
            </Button>
            <Button data-testid="cloud-confirm-ok" danger onClick={confirmCloud}>
              {t("settings.confirm_ok")}
            </Button>
          </Space>
        }
      >
        <Alert
          type="error"
          showIcon
          message={t("settings.confirm_warning_title")}
          description={t("settings.confirm_warning_desc")}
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
  const { t } = useI18n();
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
      title={t("settings.audit_title")}
      extra={
        <Space>
          <Typography.Text data-testid="audit-total" type="secondary">
            {t("settings.audit_total", { total })}
          </Typography.Text>
          <Tag color="default">{t("settings.audit_readonly_tag")}</Tag>
        </Space>
      }
    >
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Alert
          data-testid="audit-readonly"
          type="info"
          showIcon
          message={t("settings.audit_readonly_title")}
          description={t("settings.audit_readonly_desc")}
        />

        <Space wrap size="middle" align="end">
          <label style={{ display: "block" }}>
            <Typography.Text>{t("settings.filter_action")}</Typography.Text>
            <Input
              data-testid="audit-action-filter"
              aria-label={t("settings.filter_action_aria")}
              value={actionDraft}
              onChange={(event) => setActionDraft(event.target.value)}
              placeholder={t("settings.filter_action_placeholder")}
              style={{ display: "block", width: 300, marginTop: 4 }}
            />
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>{t("settings.filter_result")}</Typography.Text>
            <select
              data-testid="audit-result-filter"
              aria-label={t("settings.filter_result_aria")}
              value={resultDraft}
              onChange={(event) => setResultDraft(event.target.value as "" | AuditResult)}
              style={{ display: "block", width: 150, marginTop: 4, padding: "4px 8px" }}
            >
              <option value="">{t("settings.filter_result_all")}</option>
              <option value="ok">{t("settings.audit_result_ok")}</option>
              <option value="denied">{t("settings.audit_result_denied")}</option>
              <option value="error">{t("settings.audit_result_error")}</option>
            </select>
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>{t("settings.filter_from")}</Typography.Text>
            <Input
              data-testid="audit-from-filter"
              aria-label={t("settings.filter_from")}
              type="datetime-local"
              value={fromDraft}
              onChange={(event) => setFromDraft(event.target.value)}
              style={{ display: "block", width: 220, marginTop: 4 }}
            />
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>{t("settings.filter_to")}</Typography.Text>
            <Input
              data-testid="audit-to-filter"
              aria-label={t("settings.filter_to")}
              type="datetime-local"
              value={toDraft}
              onChange={(event) => setToDraft(event.target.value)}
              style={{ display: "block", width: 220, marginTop: 4 }}
            />
          </label>

          <Space>
            <Button data-testid="audit-filter-apply" onClick={applyFilters}>
              {t("settings.filter_apply")}
            </Button>
            <Button data-testid="audit-filter-reset" onClick={resetFilters}>
              {t("settings.filter_reset")}
            </Button>
          </Space>
        </Space>

        {auditQuery.isError ? <ProblemAlert error={auditQuery.error} /> : null}

        <Table<Schemas["AuditLog"]>
          data-testid="audit-table"
          rowKey="id"
          size="small"
          columns={auditColumns(t)}
          dataSource={auditQuery.data?.items ?? []}
          loading={auditQuery.isPending || auditQuery.isFetching}
          locale={{ emptyText: t("settings.audit_empty") }}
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
