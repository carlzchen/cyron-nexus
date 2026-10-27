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
      title: "模板",
      key: "template",
      render: (_value, record) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong>{record.template_code}</Typography.Text>
          <Typography.Text type="secondary">
            {record.template_version === null || record.template_version === undefined
              ? "版本未知"
              : `v${record.template_version}`}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "状态",
      dataIndex: "status",
      key: "status",
      render: (status: Schemas["ExportStatus"]) => {
        const meta = exportStatusMeta(status);
        return (
          <Tag color={meta.color} data-testid={`export-status-${status}`}>
            {meta.label}
          </Tag>
        );
      },
    },
    {
      title: "目录项",
      key: "counts",
      render: (_value, record) => formatItemCounts(record.item_counts),
    },
    {
      title: "生成时间",
      dataIndex: "created_at",
      key: "created_at",
      render: (value: string) => formatDateTime(value),
    },
    {
      title: "降级",
      key: "degrade",
      render: (_value, record) => <DegradeBadge level={record.degraded_level} />,
    },
    {
      title: "操作",
      key: "actions",
      render: (_value, record) => (
        <Space size="small" onClick={(event) => event.stopPropagation()}>
          <Button
            size="small"
            data-testid={`export-detail-${record.id}`}
            onClick={() => setSelectedExportId(record.id)}
          >
            详情
          </Button>
          {record.status === "awaiting_approval" && canApprove ? (
            <Button
              type="primary"
              size="small"
              data-testid={`approve-export-${record.id}`}
              onClick={() => setApproveTarget(record)}
            >
              批准导出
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
              底稿包
            </Typography.Title>
            <Typography.Text type="secondary">
              按中证协目录组装底稿包；生成完成后由名单内的复核人批准导出。
            </Typography.Text>
          </div>
          <Button type="primary" data-testid="create-export-open" onClick={() => setCreateOpen(true)}>
            新建底稿包
          </Button>
          <span data-testid="exports-viewer-roles" hidden>
            {me.data?.roles.join(",") ?? ""}
          </span>
        </div>

        <ProblemAlert error={exportsQuery.error} />

        {validProject && exportsQuery.isPending ? (
          <div data-testid="exports-loading">
            <Spin /> <Typography.Text type="secondary">加载底稿包…</Typography.Text>
          </div>
        ) : null}

        {validProject && exportsQuery.isSuccess ? (
          isEmpty ? (
            <Card>
              <Space direction="vertical" size="middle" style={{ width: "100%" }}>
                <Empty data-testid="exports-empty" description="还没有底稿包" />
                <Button type="primary" data-testid="create-export-empty" onClick={() => setCreateOpen(true)}>
                  新建底稿包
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
      setValidationError("请选择底稿模板");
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
    label: `${template.name}（${template.code} v${template.version}${template.is_builtin ? " · 内置" : ""}）`,
  }));

  return (
    <Modal
      open
      title="新建底稿包"
      onCancel={onClose}
      footer={[
        <Button key="cancel" onClick={onClose}>
          取消
        </Button>,
        <Button
          key="submit"
          type="primary"
          loading={createMutation.isPending}
          data-testid="create-export-submit"
          onClick={submit}
        >
          开始生成
        </Button>,
      ]}
    >
      <div data-testid="create-export-modal">
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          <Typography.Text type="secondary">
            组装任务在后台执行；生成完成后状态变为“待批准”，需要名单内的复核人批准才能导出。
          </Typography.Text>

          {templatesQuery.isPending ? (
            <div data-testid="templates-loading">
              <Spin /> <Typography.Text type="secondary">加载模板…</Typography.Text>
            </div>
          ) : null}
          <ProblemAlert error={templatesQuery.error} />

          <label style={{ display: "block" }}>
            <Typography.Text>底稿模板</Typography.Text>
            <Select
              style={{ display: "block", width: "100%", marginTop: 4 }}
              data-testid="create-export-template"
              placeholder="选择模板"
              value={templateId}
              options={options}
              onChange={(value) => setTemplateId(value)}
            />
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>备注（可选）</Typography.Text>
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
      title={detail ? `底稿包 ${detail.template_code}` : "底稿包详情"}
    >
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <ProblemAlert error={detailQuery.error} />

        {detail ? (
          <Card size="small" title="概览" data-testid="export-detail-overview">
            <Descriptions size="small" column={2}>
              <Descriptions.Item label="模板">
                {detail.template_code}
                {detail.template_version === null || detail.template_version === undefined
                  ? ""
                  : ` v${detail.template_version}`}
              </Descriptions.Item>
              <Descriptions.Item label="状态">
                {(() => {
                  const meta = exportStatusMeta(detail.status);
                  return <Tag color={meta.color}>{meta.label}</Tag>;
                })()}
              </Descriptions.Item>
              <Descriptions.Item label="目录项">{formatItemCounts(detail.item_counts)}</Descriptions.Item>
              <Descriptions.Item label="生成时间">{formatDateTime(detail.created_at)}</Descriptions.Item>
              <Descriptions.Item label="降级">
                <DegradeBadge level={detail.degraded_level} />
              </Descriptions.Item>
              <Descriptions.Item label="批准时间">{formatDateTime(detail.approved_at)}</Descriptions.Item>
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
                  批准导出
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
    { title: "目录编号", dataIndex: "code", key: "code", width: 150 },
    {
      title: "名称",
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
      title: "状态",
      dataIndex: "status",
      key: "status",
      width: 120,
      render: (status: Schemas["ExportItemStatus"], item) => {
        const meta = exportItemStatusMeta(status);
        return (
          <Tag color={meta.color} data-testid={`export-item-status-${item.code}`}>
            {meta.label}
          </Tag>
        );
      },
    },
    {
      title: "草稿预览",
      key: "preview",
      render: (_value, item) => canPreview && item.status === "generated" ? (
        <Button size="small" data-testid={`preview-item-${item.code}`} onClick={() => setPreviewCode(item.code)}>
          查看文本
        </Button>
      ) : null,
    },
    {
      title: "原因 / 位置",
      key: "reason",
      render: (_value, item) => (
        <Typography.Text data-testid={`export-item-reason-${item.code}`}>{itemReason(item)}</Typography.Text>
      ),
    },
  ];

  return (
    <Card size="small" title="manifest 与目录项" data-testid="manifest-card">
      {manifestQuery.isPending ? (
        <div data-testid="manifest-loading">
          <Spin /> <Typography.Text type="secondary">加载 manifest…</Typography.Text>
        </div>
      ) : null}

      <ProblemAlert error={manifestQuery.error} />
      <Modal open={previewCode !== null} onCancel={() => setPreviewCode(null)} footer={null} title="待批准底稿：文本预览" width={800}>
        <Alert type="info" showIcon message="这是待复核的文本预览，版式和图像可能未展示；不能作为正式底稿。" />
        {previewQuery.isFetching ? <Spin /> : null}
        <ProblemAlert error={previewQuery.error} />
        {previewQuery.data ? (
          <div data-testid="export-preview-content">
            <Typography.Title level={5}>{previewQuery.data.title}</Typography.Title>
            {previewQuery.data.truncated ? <Alert type="warning" message="内容过长，预览已截断。" /> : null}
            {previewQuery.data.images_omitted ? <Alert type="warning" message="原文件包含图像，本预览不显示图像。" /> : null}
            <Typography.Paragraph style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{previewQuery.data.text}</Typography.Paragraph>
          </div>
        ) : null}
      </Modal>

      {manifest ? (
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          <Descriptions size="small" column={2} data-testid="manifest-summary">
            <Descriptions.Item label="manifest SHA-256">
              <Typography.Text code>{manifest.manifest_sha256}</Typography.Text>
            </Descriptions.Item>
            <Descriptions.Item label="生成时间">{formatDateTime(manifest.generated_at)}</Descriptions.Item>
            <Descriptions.Item label="模板">
              {manifest.template_code} v{manifest.template_version}
            </Descriptions.Item>
            <Descriptions.Item label="规则集版本">
              {formatRuleSetVersions(manifest.rule_set_versions)}
            </Descriptions.Item>
            <Descriptions.Item label="降级">
              <DegradeBadge level={manifest.degraded_level} />
            </Descriptions.Item>
            <Descriptions.Item label="文件数">{manifest.files.length}</Descriptions.Item>
          </Descriptions>

          <div data-testid="manifest-download">
            <Space wrap>
              <Button type="primary" data-testid="manifest-download-button" disabled={!manifest.download_url} onClick={() => void download()}>
                下载底稿包
              </Button>
              <Typography.Text type="secondary" data-testid="manifest-download-countdown">
                {!manifest.download_url
                  ? "正式底稿需批准后由项目复核人下载"
                  : remaining === null
                    ? "下载地址准备中"
                    : remaining > 0
                    ? `下载地址剩余 ${remaining} 秒`
                    : "下载地址已过期，点击下载将重新获取"}
              </Typography.Text>
            </Space>
          </div>

          <Space wrap>
            <Button
              data-testid="manifest-revalidate"
              loading={manifestQuery.isFetching}
              onClick={() => void revalidate()}
            >
              复验 manifest
            </Button>
            {verification !== null ? (
              <Alert
                data-testid="manifest-verify-result"
                type={verification.mismatched === 0 ? "success" : "warning"}
                showIcon
                message={
                  verification.mismatched === 0
                    ? `复验完成：${verification.checked} 个目录项与 manifest 的 SHA-256 一致`
                    : `复验完成：${verification.mismatched} 个目录项的 SHA-256 与 manifest 不一致`
                }
              />
            ) : null}
          </Space>

          <div>
            <Typography.Title level={5} style={{ marginBottom: 8 }}>
              目录项（按编号排序）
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
              manifest 文件
            </Typography.Title>
            <Table<Schemas["ExportManifestEntry"]>
              rowKey="path"
              size="small"
              data-testid="manifest-files-table"
              pagination={false}
              dataSource={manifest.files}
              columns={[
                { title: "路径", dataIndex: "path", key: "path" },
                {
                  title: "大小",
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
            项目 {projectId}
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
      setValidationError("请填写批准理由");
      return;
    }
    setValidationError(null);
    approveMutation.mutate({ reason: trimmed });
  };

  return (
    <Modal
      open
      title="批准导出"
      onCancel={onClose}
      footer={[
        <Button key="cancel" onClick={onClose}>
          取消
        </Button>,
        <Button
          key="submit"
          type="primary"
          loading={approveMutation.isPending}
          data-testid="approve-export-submit"
          onClick={submit}
        >
          确认批准
        </Button>,
      ]}
    >
      <div data-testid="approve-export-modal">
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          <Alert
            type="warning"
            showIcon
            message="批准后底稿包状态变为“已批准”，不能再修改。"
            description={`模板：${exportRecord.template_code}`}
          />

          <label style={{ display: "block" }}>
            <Typography.Text>批准理由（必填）</Typography.Text>
            <Input.TextArea
              data-testid="approve-export-reason"
              rows={3}
              value={reason}
              placeholder="说明复核结论与批准依据"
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
