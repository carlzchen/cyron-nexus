import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Drawer,
  Empty,
  Input,
  Modal,
  Select,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
} from "antd";
import type { TableProps } from "antd";
import { useMutation, useQuery, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { useMe } from "@/api/hooks";
import { DegradeBadge, ProblemAlert } from "@/components";
import { useI18n } from "@/i18n";
import {
  exportItemStatusMeta,
  exportStatusMeta,
  formatBytes,
  formatDateTime,
  formatItemCounts,
  formatRuleSetVersions,
  itemReason,
} from "./format";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DOWNLOAD_TTL_MS = 60_000;

function byCreatedAtDesc(left: Schemas["Export"], right: Schemas["Export"]): number {
  return right.created_at.localeCompare(left.created_at) || right.id.localeCompare(left.id);
}

function byCode(left: Schemas["ExportItem"], right: Schemas["ExportItem"]): number {
  return left.code.localeCompare(right.code, undefined, { numeric: true }) || left.sort_order - right.sort_order;
}

/** Exports page: list, create, inspect items/manifest and approve a draft package. */
export default function ExportsPage() {
  const { t } = useI18n();
  const { id } = useParams<{ id: string }>();
  const projectId = id ?? "";
  const validProject = UUID_RE.test(projectId);
  const [createOpen, setCreateOpen] = useState(false);
  const [selectedExportId, setSelectedExportId] = useState<string | null>(null);
  const [approveTarget, setApproveTarget] = useState<Schemas["Export"] | null>(null);
  const me = useMe();

  const exportsQuery = useQuery({
    queryKey: ["exports", projectId],
    queryFn: async (): Promise<Schemas["ExportPage"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/exports", {
          params: { path: { project_id: projectId } },
        }),
      ),
    enabled: validProject,
    // The build runs as a background task; poll while anything is pending/building and stop after.
    refetchInterval: (query) => {
      const items = query.state.data?.items ?? [];
      return items.some((item) => item.status === "pending" || item.status === "building") ? 3000 : false;
    },
  });

  const exports = useMemo(
    () => [...(exportsQuery.data?.items ?? [])].sort(byCreatedAtDesc),
    [exportsQuery.data],
  );
  const hasAwaiting = exports.some((item) => item.status === "awaiting_approval");
  const hasReviewerRole = me.data?.roles.includes("reviewer") ?? false;

  const membersQuery = useQuery({
    queryKey: ["project", projectId, "members"],
    queryFn: async (): Promise<Schemas["ProjectMember"][]> =>
      unwrap(
        await api.GET("/projects/{project_id}/members", {
          params: { path: { project_id: projectId } },
        }),
      ),
    enabled: validProject && hasReviewerRole && hasAwaiting,
  });

  const canApprove = useMemo(() => {
    if (!hasReviewerRole) return false;
    const mine = (membersQuery.data ?? []).filter((member) => member.user_id === me.data?.user_id);
    if (!mine.some((member) => member.member_role === "reviewer")) return false;
    // Four-eyes rule: an analyst (including the project creator) may never approve.
    return !mine.some((member) => member.member_role === "analyst");
  }, [hasReviewerRole, membersQuery.data, me.data?.user_id]);

  const columns: TableProps<Schemas["Export"]>["columns"] = [
    {
      title: t("exports.template"),
      key: "template",
      render: (_value, record) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong>{record.template_code}</Typography.Text>
          <Typography.Text type="secondary">
            {record.template_version === null || record.template_version === undefined
              ? t("exports.version_unknown")
              : `v${record.template_version}`}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: t("exports.status"),
      dataIndex: "status",
      key: "status",
      render: (status: Schemas["ExportStatus"]) => {
        const meta = exportStatusMeta(status, t);
        return (
          <Tag color={meta.color} data-testid={`export-status-${status}`}>
            {meta.label}
          </Tag>
        );
      },
    },
    {
      title: t("exports.item_counts"),
      key: "counts",
      render: (_value, record) => formatItemCounts(record.item_counts, t),
    },
    {
      title: t("exports.created_at"),
      dataIndex: "created_at",
      key: "created_at",
      render: (value: string) => formatDateTime(value),
    },
    {
      title: t("exports.degrade"),
      key: "degrade",
      render: (_value, record) => <DegradeBadge level={record.degraded_level} />,
    },
    {
      title: t("exports.actions"),
      key: "actions",
      render: (_value, record) => (
        <Space size="small" onClick={(event) => event.stopPropagation()}>
          <Button
            size="small"
            data-testid={`export-detail-${record.id}`}
            onClick={() => setSelectedExportId(record.id)}
          >
            {t("exports.detail")}
          </Button>
          {record.status === "awaiting_approval" && canApprove ? (
            <Button
              type="primary"
              size="small"
              data-testid={`approve-export-${record.id}`}
              onClick={() => setApproveTarget(record)}
            >
              {t("exports.approve")}
            </Button>
          ) : null}
        </Space>
      ),
    },
  ];

  const isEmpty = exportsQuery.isSuccess && exports.length === 0;

  return (
    <div data-testid="page-exports" style={{ maxWidth: 1200, margin: "0 auto" }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 16 }}>
          <div>
            <Typography.Title level={3} style={{ marginBottom: 4 }}>
              {t("exports.title")}
            </Typography.Title>
            <Typography.Text type="secondary">
              {t("exports.subtitle")}
            </Typography.Text>
          </div>
          <Button type="primary" data-testid="create-export-open" onClick={() => setCreateOpen(true)}>
            {t("exports.create")}
          </Button>
          <span data-testid="exports-viewer-roles" hidden>
            {me.data?.roles.join(",") ?? ""}
          </span>
        </div>

        <ProblemAlert error={exportsQuery.error} />

        {validProject && exportsQuery.isPending ? (
          <div data-testid="exports-loading">
            <Spin /> <Typography.Text type="secondary">{t("exports.loading")}</Typography.Text>
          </div>
        ) : null}

        {validProject && exportsQuery.isSuccess ? (
          isEmpty ? (
            <Card>
              <Space direction="vertical" size="middle" style={{ width: "100%" }}>
                <Empty data-testid="exports-empty" description={t("exports.empty")} />
                <Button type="primary" data-testid="create-export-empty" onClick={() => setCreateOpen(true)}>
                  {t("exports.create")}
                </Button>
              </Space>
            </Card>
          ) : (
            <Table<Schemas["Export"]>
              rowKey="id"
              data-testid="exports-table"
              size="small"
              columns={columns}
              dataSource={exports}
              pagination={false}
              onRow={(record) => ({
                "data-testid": `export-row-${record.id}`,
                style: { cursor: "pointer" },
                onClick: () => setSelectedExportId(record.id),
              })}
            />
          )
        ) : null}
      </Space>

      {createOpen ? <CreateExportModal projectId={projectId} onClose={() => setCreateOpen(false)} /> : null}

      {selectedExportId !== null ? (
        <ExportDetailDrawer
          projectId={projectId}
          exportId={selectedExportId}
          canApprove={canApprove}
          onClose={() => setSelectedExportId(null)}
          onApprove={setApproveTarget}
        />
      ) : null}

      {approveTarget !== null ? (
        <ApproveExportModal
          key={approveTarget.id}
          projectId={projectId}
          exportRecord={approveTarget}
          onClose={() => setApproveTarget(null)}
        />
      ) : null}
    </div>
  );
}

function CreateExportModal({ projectId, onClose }: { projectId: string; onClose: () => void }) {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const [templateId, setTemplateId] = useState<string | undefined>();
  const [note, setNote] = useState("");
  const [validationError, setValidationError] = useState<string | null>(null);

  const templatesQuery = useQuery({
    queryKey: ["templates"],
    queryFn: async (): Promise<Schemas["TemplatePage"]> => unwrap(await api.GET("/templates")),
  });

  const createMutation = useMutation({
    mutationFn: async (body: Schemas["ExportCreate"]): Promise<Schemas["Export"]> =>
      unwrap(
        await api.POST("/projects/{project_id}/exports", {
          params: { path: { project_id: projectId } },
          body,
        }),
      ),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["exports", projectId] });
      onClose();
    },
  });

  const submit = () => {
    if (!templateId) {
      setValidationError(t("exports.template_required"));
      return;
    }
    setValidationError(null);
    const body: Schemas["ExportCreate"] = { template_id: templateId };
    const trimmed = note.trim();
    if (trimmed !== "") body.note = trimmed;
    createMutation.mutate(body);
  };

  const templates = (templatesQuery.data?.items ?? []).filter((template) => template.status !== "disabled");
  const options = templates.map((template) => ({
    value: template.id,
    label: template.is_builtin
      ? t("exports.template_option_builtin", {
          name: template.name,
          code: template.code,
          version: template.version,
        })
      : t("exports.template_option", {
          name: template.name,
          code: template.code,
          version: template.version,
        }),
  }));

  return (
    <Modal
      open
      title={t("exports.create_title")}
      onCancel={onClose}
      footer={[
        <Button key="cancel" onClick={onClose}>
          {t("exports.cancel")}
        </Button>,
        <Button
          key="submit"
          type="primary"
          loading={createMutation.isPending}
          data-testid="create-export-submit"
          onClick={submit}
        >
          {t("exports.create_submit")}
        </Button>,
      ]}
    >
      <div data-testid="create-export-modal">
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          <Typography.Text type="secondary">
            {t("exports.create_hint")}
          </Typography.Text>

          {templatesQuery.isPending ? (
            <div data-testid="templates-loading">
              <Spin /> <Typography.Text type="secondary">{t("exports.templates_loading")}</Typography.Text>
            </div>
          ) : null}
          <ProblemAlert error={templatesQuery.error} />

          <label style={{ display: "block" }}>
            <Typography.Text>{t("exports.template_label")}</Typography.Text>
            <Select
              style={{ display: "block", width: "100%", marginTop: 4 }}
              data-testid="create-export-template"
              placeholder={t("exports.template_placeholder")}
              value={templateId}
              options={options}
              onChange={(value) => setTemplateId(value)}
            />
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>{t("exports.note_label")}</Typography.Text>
            <Input.TextArea
              data-testid="create-export-note"
              rows={3}
              maxLength={1000}
              value={note}
              onChange={(event) => setNote(event.target.value)}
            />
          </label>

          {validationError !== null ? (
            <Alert data-testid="create-export-validation" type="error" showIcon message={validationError} />
          ) : null}
          <ProblemAlert error={createMutation.error} />
        </Space>
      </div>
    </Modal>
  );
}

function ExportDetailDrawer({
  projectId,
  exportId,
  canApprove,
  onClose,
  onApprove,
}: {
  projectId: string;
  exportId: string;
  canApprove: boolean;
  onClose: () => void;
  onApprove: (record: Schemas["Export"]) => void;
}) {
  const { t } = useI18n();
  const detailQuery = useQuery({
    queryKey: ["export", projectId, exportId],
    queryFn: async (): Promise<Schemas["Export"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/exports/{export_id}", {
          params: { path: { project_id: projectId, export_id: exportId } },
        }),
      ),
  });

  const manifestQuery = useQuery({
    queryKey: ["export-manifest", projectId, exportId],
    queryFn: async (): Promise<Schemas["ExportManifest"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/exports/{export_id}/manifest", {
          params: { path: { project_id: projectId, export_id: exportId } },
        }),
      ),
    enabled: detailQuery.isSuccess,
  });

  const detail = detailQuery.data;

  return (
    <Drawer
      open
      width={980}
      onClose={onClose}
      data-testid="export-detail-drawer"
      title={detail ? t("exports.drawer_title", { code: detail.template_code }) : t("exports.drawer_title_generic")}
    >
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <ProblemAlert error={detailQuery.error} />

        {detail ? (
          <Card size="small" title={t("exports.overview")} data-testid="export-detail-overview">
            <Descriptions size="small" column={2}>
              <Descriptions.Item label={t("exports.template")}>
                {detail.template_code}
                {detail.template_version === null || detail.template_version === undefined
                  ? ""
                  : ` v${detail.template_version}`}
              </Descriptions.Item>
              <Descriptions.Item label={t("exports.status")}>
                {(() => {
                  const meta = exportStatusMeta(detail.status, t);
                  return <Tag color={meta.color}>{meta.label}</Tag>;
                })()}
              </Descriptions.Item>
              <Descriptions.Item label={t("exports.item_counts")}>{formatItemCounts(detail.item_counts, t)}</Descriptions.Item>
              <Descriptions.Item label={t("exports.created_at")}>{formatDateTime(detail.created_at)}</Descriptions.Item>
              <Descriptions.Item label={t("exports.degrade")}>
                <DegradeBadge level={detail.degraded_level} />
              </Descriptions.Item>
              <Descriptions.Item label={t("exports.approved_at")}>{formatDateTime(detail.approved_at)}</Descriptions.Item>
            </Descriptions>
            {detail.error ? (
              <Alert data-testid="export-detail-error" type="error" showIcon message={detail.error} />
            ) : null}
            {detail.status === "awaiting_approval" && canApprove ? (
              <div style={{ marginTop: 12 }}>
                <Button
                  type="primary"
                  data-testid={`approve-export-detail-${detail.id}`}
                  onClick={() => onApprove(detail)}
                >
                  {t("exports.approve")}
                </Button>
              </div>
            ) : null}
          </Card>
        ) : null}

        {detailQuery.isSuccess ? (
          <ManifestCard projectId={projectId} exportId={exportId} canPreview={canApprove} manifestQuery={manifestQuery} />
        ) : null}
      </Space>
    </Drawer>
  );
}

function ManifestCard({
  projectId,
  exportId,
  canPreview,
  manifestQuery,
}: {
  projectId: string;
  exportId: string;
  canPreview: boolean;
  manifestQuery: UseQueryResult<Schemas["ExportManifest"], Error>;
}) {
  const { t } = useI18n();
  const [previewCode, setPreviewCode] = useState<string | null>(null);
  const previewQuery = useQuery({
    queryKey: ["export-item-preview", projectId, exportId, previewCode],
    queryFn: async (): Promise<Schemas["ExportItemPreview"]> =>
      unwrap(await api.GET("/projects/{project_id}/exports/{export_id}/items/{code}/preview", {
        params: { path: { project_id: projectId, export_id: exportId, code: previewCode ?? "" } },
      })),
    enabled: previewCode !== null,
    retry: false,
  });
  const [verification, setVerification] = useState<
    { checked: number; mismatched: number; at: number } | null
  >(null);

  const revalidate = async () => {
    const result = await manifestQuery.refetch();
    const fresh = result.data;
    if (!fresh) return;
    const fileHashes = new Map(fresh.files.map((file) => [file.path, file.sha256]));
    const comparable = fresh.items.filter(
      (item) => item.object_key !== null && item.object_key !== undefined && item.sha256 !== null && item.sha256 !== undefined,
    );
    const mismatched = comparable.filter((item) => {
      const expected = fileHashes.get(item.object_key as string);
      return expected !== undefined && expected !== item.sha256;
    }).length;
    setVerification({ checked: comparable.length, mismatched, at: Date.now() });
  };

  const manifest = manifestQuery.data;
  const expiresAt = manifestQuery.dataUpdatedAt > 0 ? manifestQuery.dataUpdatedAt + DOWNLOAD_TTL_MS : null;
  const remaining = useRemainingSeconds(expiresAt);

  const download = async () => {
    let current = manifestQuery.data;
    if (!current || expiresAt === null || Date.now() >= expiresAt) {
      const result = await manifestQuery.refetch();
      current = result.data;
    }
    if (current?.download_url) {
      window.open(current.download_url, "_blank", "noopener,noreferrer");
    }
  };

  const itemColumns: TableProps<Schemas["ExportItem"]>["columns"] = [
    { title: t("exports.col.code"), dataIndex: "code", key: "code", width: 150 },
    {
      title: t("exports.col.name"),
      dataIndex: "title",
      key: "title",
      render: (value: string, item) => (
        <Typography.Text
          data-testid={`export-item-title-${item.code}`}
          style={{ whiteSpace: "normal", wordBreak: "break-word", overflowWrap: "anywhere" }}
        >
          {value}
        </Typography.Text>
      ),
    },
    {
      title: t("exports.status"),
      dataIndex: "status",
      key: "status",
      width: 120,
      render: (status: Schemas["ExportItemStatus"], item) => {
        const meta = exportItemStatusMeta(status, t);
        return (
          <Tag color={meta.color} data-testid={`export-item-status-${item.code}`}>
            {meta.label}
          </Tag>
        );
      },
    },
    {
      title: t("exports.col.preview"),
      key: "preview",
      render: (_value, item) => canPreview && item.status === "generated" ? (
        <Button size="small" data-testid={`preview-item-${item.code}`} onClick={() => setPreviewCode(item.code)}>
          {t("exports.view_text")}
        </Button>
      ) : null,
    },
    {
      title: t("exports.col.reason"),
      key: "reason",
      render: (_value, item) => (
        <Typography.Text data-testid={`export-item-reason-${item.code}`}>{itemReason(item, t)}</Typography.Text>
      ),
    },
  ];

  return (
    <Card size="small" title={t("exports.manifest_title")} data-testid="manifest-card">
      {manifestQuery.isPending ? (
        <div data-testid="manifest-loading">
          <Spin /> <Typography.Text type="secondary">{t("exports.manifest_loading")}</Typography.Text>
        </div>
      ) : null}

      <ProblemAlert error={manifestQuery.error} />
      <Modal open={previewCode !== null} onCancel={() => setPreviewCode(null)} footer={null} title={t("exports.preview_title")} width={800}>
        <Alert type="info" showIcon message={t("exports.preview_notice")} />
        {previewQuery.isFetching ? <Spin /> : null}
        <ProblemAlert error={previewQuery.error} />
        {previewQuery.data ? (
          <div data-testid="export-preview-content">
            <Typography.Title level={5}>{previewQuery.data.title}</Typography.Title>
            {previewQuery.data.truncated ? <Alert type="warning" message={t("exports.preview_truncated")} /> : null}
            {previewQuery.data.images_omitted ? <Alert type="warning" message={t("exports.preview_images_omitted")} /> : null}
            <Typography.Paragraph style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{previewQuery.data.text}</Typography.Paragraph>
          </div>
        ) : null}
      </Modal>

      {manifest ? (
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          <Descriptions size="small" column={2} data-testid="manifest-summary">
            <Descriptions.Item label={t("exports.manifest_sha")}>
              <Typography.Text code>{manifest.manifest_sha256}</Typography.Text>
            </Descriptions.Item>
            <Descriptions.Item label={t("exports.created_at")}>{formatDateTime(manifest.generated_at)}</Descriptions.Item>
            <Descriptions.Item label={t("exports.template")}>
              {manifest.template_code} v{manifest.template_version}
            </Descriptions.Item>
            <Descriptions.Item label={t("exports.rule_set_versions")}>
              {formatRuleSetVersions(manifest.rule_set_versions, t)}
            </Descriptions.Item>
            <Descriptions.Item label={t("exports.degrade")}>
              <DegradeBadge level={manifest.degraded_level} />
            </Descriptions.Item>
            <Descriptions.Item label={t("exports.file_count")}>{manifest.files.length}</Descriptions.Item>
          </Descriptions>

          <div data-testid="manifest-download">
            <Space wrap>
              <Button type="primary" data-testid="manifest-download-button" disabled={!manifest.download_url} onClick={() => void download()}>
                {t("exports.download")}
              </Button>
              <Typography.Text type="secondary" data-testid="manifest-download-countdown">
                {!manifest.download_url
                  ? t("exports.download_needs_approval")
                  : remaining === null
                    ? t("exports.download_preparing")
                    : remaining > 0
                    ? t("exports.download_remaining", { seconds: remaining })
                    : t("exports.download_expired")}
              </Typography.Text>
            </Space>
          </div>

          <Space wrap>
            <Button
              data-testid="manifest-revalidate"
              loading={manifestQuery.isFetching}
              onClick={() => void revalidate()}
            >
              {t("exports.revalidate")}
            </Button>
            {verification !== null ? (
              <Alert
                data-testid="manifest-verify-result"
                type={verification.mismatched === 0 ? "success" : "warning"}
                showIcon
                message={
                  verification.mismatched === 0
                    ? t("exports.revalidate_ok", { checked: verification.checked })
                    : t("exports.revalidate_mismatch", { mismatched: verification.mismatched })
                }
              />
            ) : null}
          </Space>

          <div>
            <Typography.Title level={5} style={{ marginBottom: 8 }}>
              {t("exports.items_title")}
            </Typography.Title>
            <Table<Schemas["ExportItem"]>
              rowKey="code"
              size="small"
              tableLayout="fixed"
              data-testid="export-items-table"
              pagination={false}
              columns={itemColumns}
              dataSource={[...manifest.items].sort(byCode)}
            />
          </div>

          <div>
            <Typography.Title level={5} style={{ marginBottom: 8 }}>
              {t("exports.manifest_files_title")}
            </Typography.Title>
            <Table<Schemas["ExportManifestEntry"]>
              rowKey="path"
              size="small"
              data-testid="manifest-files-table"
              pagination={false}
              dataSource={manifest.files}
              columns={[
                { title: t("exports.col.path"), dataIndex: "path", key: "path" },
                {
                  title: t("exports.col.size"),
                  dataIndex: "bytes",
                  key: "bytes",
                  width: 120,
                  render: (value: number) => formatBytes(value),
                },
                {
                  title: "SHA-256",
                  dataIndex: "sha256",
                  key: "sha256",
                  width: 300,
                  render: (value: string) => <Typography.Text code>{value}</Typography.Text>,
                },
              ]}
            />
          </div>

          <Typography.Text type="secondary" data-testid="manifest-project">
            {t("exports.project", { projectId })}
          </Typography.Text>
        </Space>
      ) : null}
    </Card>
  );
}

function useRemainingSeconds(expiresAt: number | null): number | null {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (expiresAt === null) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [expiresAt]);

  if (expiresAt === null) return null;
  return Math.max(0, Math.ceil((expiresAt - now) / 1000));
}

function ApproveExportModal({
  projectId,
  exportRecord,
  onClose,
}: {
  projectId: string;
  exportRecord: Schemas["Export"];
  onClose: () => void;
}) {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const [reason, setReason] = useState("");
  const [validationError, setValidationError] = useState<string | null>(null);

  const approveMutation = useMutation({
    mutationFn: async (body: Schemas["ReasonBody"]): Promise<Schemas["Export"]> =>
      unwrap(
        await api.POST("/projects/{project_id}/exports/{export_id}:approve", {
          params: { path: { project_id: projectId, export_id: exportRecord.id } },
          body,
        }),
      ),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["exports", projectId] }),
        queryClient.invalidateQueries({ queryKey: ["export", projectId, exportRecord.id] }),
        queryClient.invalidateQueries({ queryKey: ["export-manifest", projectId, exportRecord.id] }),
      ]);
      onClose();
    },
  });

  const submit = () => {
    const trimmed = reason.trim();
    if (trimmed === "") {
      setValidationError(t("exports.approve_reason_required"));
      return;
    }
    setValidationError(null);
    approveMutation.mutate({ reason: trimmed });
  };

  return (
    <Modal
      open
      title={t("exports.approve_title")}
      onCancel={onClose}
      footer={[
        <Button key="cancel" onClick={onClose}>
          {t("exports.cancel")}
        </Button>,
        <Button
          key="submit"
          type="primary"
          loading={approveMutation.isPending}
          data-testid="approve-export-submit"
          onClick={submit}
        >
          {t("exports.approve_submit")}
        </Button>,
      ]}
    >
      <div data-testid="approve-export-modal">
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          <Alert
            type="warning"
            showIcon
            message={t("exports.approve_warning")}
            description={t("exports.approve_template", { code: exportRecord.template_code })}
          />

          <label style={{ display: "block" }}>
            <Typography.Text>{t("exports.approve_reason_label")}</Typography.Text>
            <Input.TextArea
              data-testid="approve-export-reason"
              rows={3}
              value={reason}
              placeholder={t("exports.approve_reason_placeholder")}
              onChange={(event) => setReason(event.target.value)}
            />
          </label>

          {validationError !== null ? (
            <Alert data-testid="approve-export-validation" type="error" showIcon message={validationError} />
          ) : null}
          <ProblemAlert error={approveMutation.error} />
        </Space>
      </div>
    </Modal>
  );
}
