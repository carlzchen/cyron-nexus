/**
 * Page: uploads — private material upload batches (US-23 / spec 10.3).
 *
 * Analysts upload the issuer-provided bank statements, contracts, visit
 * records and confirmations. Everything is validated in the browser first
 * (type / size / count) so that obvious mistakes never reach the gateway.
 * The page states up front that private material is processed by the local
 * model by default, and it keeps the synthetic-data badge loud and visible.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import type { ChangeEvent, DragEvent } from "react";
import { Alert, Button, Card, Checkbox, Empty, Input, Progress, Skeleton, Space, Tag, Typography, theme } from "antd";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import dayjs from "dayjs";
import { useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { ProblemAlert } from "@/components";

export const MAX_FILES = 20;
export const MAX_FILE_BYTES = 100 * 1024 * 1024;
export const SUPPORTED_EXTENSIONS = ["xlsx", "csv", "pdf", "docx", "jpg", "jpeg", "png"] as const;
export const SUPPORTED_TYPES_LABEL = "xlsx、csv、pdf、docx、jpg、png";

type UploadDocType = Schemas["UploadBatchCreate"]["doc_type"];

const DOC_TYPE_OPTIONS: { value: UploadDocType; label: string }[] = [
  { value: "bank_statement", label: "银行流水" },
  { value: "contract", label: "合同" },
  { value: "visit_record", label: "走访记录" },
  { value: "confirmation", label: "函证" },
  { value: "other", label: "其他" },
];

export const DOC_TYPE_LABELS: Record<string, string> = Object.fromEntries(
  DOC_TYPE_OPTIONS.map((option) => [option.value, option.label]),
);

const BATCH_STATUS_META: Record<Schemas["UploadBatchStatus"], { label: string; color: string }> = {
  open: { label: "待处理", color: "default" },
  processing: { label: "处理中", color: "processing" },
  imported: { label: "已导入", color: "success" },
  failed: { label: "失败", color: "error" },
};

const PARSE_STATUS_META: Record<Schemas["ParseStatus"], { label: string; color: string }> = {
  pending: { label: "待解析", color: "default" },
  parsing: { label: "解析中", color: "processing" },
  parsed: { label: "已解析", color: "success" },
  partial: { label: "部分解析", color: "warning" },
  failed: { label: "解析失败", color: "error" },
};

export function extensionOf(name: string): string {
  const index = name.lastIndexOf(".");
  return index >= 0 ? name.slice(index + 1).toLowerCase() : "";
}

export type FileValidation = { files: File[]; messages: string[] };

/**
 * Front-end pre-validation: only supported extensions, at most 100 MiB per
 * file and at most 20 files per batch. Files that fail stay out of the
 * selection; files already selected are always kept.
 */
export function validateFiles(incoming: File[], existing: File[] = []): FileValidation {
  const kept = [...existing];
  const unsupported: string[] = [];
  const tooLarge: string[] = [];

  for (const file of incoming) {
    if (!(SUPPORTED_EXTENSIONS as readonly string[]).includes(extensionOf(file.name))) {
      unsupported.push(file.name);
      continue;
    }
    if (file.size > MAX_FILE_BYTES) {
      tooLarge.push(file.name);
      continue;
    }
    const duplicate = kept.some(
      (item) => item.name === file.name && item.size === file.size && item.lastModified === file.lastModified,
    );
    if (!duplicate) kept.push(file);
  }

  const truncated = kept.length > MAX_FILES;
  const files = truncated ? kept.slice(0, MAX_FILES) : kept;
  const messages: string[] = [];
  if (unsupported.length > 0) {
    messages.push(`不支持的文件类型：${unsupported.join("、")}。支持的类型：${SUPPORTED_TYPES_LABEL}`);
  }
  if (tooLarge.length > 0) {
    messages.push(`文件过大：${tooLarge.join("、")}（单文件上限 100 MiB）`);
  }
  if (truncated) {
    messages.push(`一次最多上传 ${MAX_FILES} 个文件，已截断为前 ${MAX_FILES} 个`);
  }
  return { files, messages };
}

/** Earliest retention date across the batch files (the delete deadline). */
export function earliestRetention(batch: Schemas["UploadBatch"]): string | null {
  const dates = batch.files
    .map((file) => file.retention_until)
    .filter((date): date is string => typeof date === "string" && date.length > 0);
  if (dates.length === 0) return null;
  return dates.reduce((earliest, date) => (date < earliest ? date : earliest));
}

export function isRetentionExpired(retention: string | null, today: string): boolean {
  return retention !== null && retention < today;
}

export function batchIsSynthetic(batch: Schemas["UploadBatch"]): boolean {
  return batch.files.some((file) => file.is_synthetic);
}

function todayIso(): string {
  return dayjs().format("YYYY-MM-DD");
}

function formatBytes(size: number): string {
  if (size >= 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(1)} MiB`;
  if (size >= 1024) return `${(size / 1024).toFixed(1)} KiB`;
  return `${size} B`;
}

function formatDateTime(value: string): string {
  const parsed = dayjs(value);
  return parsed.isValid() ? parsed.format("YYYY-MM-DD HH:mm") : value;
}

/** Build the multipart body for `POST /projects/{project_id}/uploads`. */
export function buildUploadFormData(
  files: File[],
  docType: UploadDocType,
  note: string,
  synthetic: boolean,
): FormData {
  const form = new FormData();
  for (const file of files) form.append("files", file, file.name);
  form.append("doc_type", docType);
  form.append("is_synthetic", String(synthetic));
  const trimmedNote = note.trim();
  if (trimmedNote.length > 0) form.append("note", trimmedNote);
  return form;
}

/** Batches list must put the just-created batch on top, then newest first. */
function mergeBatches(
  created: Schemas["UploadBatch"] | null,
  server: Schemas["UploadBatch"][],
  overrides: Record<string, Schemas["UploadBatchStatus"]>,
): Schemas["UploadBatch"][] {
  const seen = new Set<string>();
  const merged: Schemas["UploadBatch"][] = [];
  if (created !== null) {
    merged.push(created);
    seen.add(created.id);
  }
  for (const batch of server) {
    if (seen.has(batch.id)) continue;
    merged.push(batch);
    seen.add(batch.id);
  }
  return merged.map((batch) => {
    const override = overrides[batch.id];
    return override !== undefined && override !== batch.status ? { ...batch, status: override } : batch;
  });
}

export default function UploadsPage() {
  const { token } = theme.useToken();
  const { id } = useParams<{ id: string }>();
  const projectId = id ?? "";
  const queryClient = useQueryClient();
  const inputRef = useRef<HTMLInputElement>(null);

  const [files, setFiles] = useState<File[]>([]);
  const [validationMessages, setValidationMessages] = useState<string[]>([]);
  const [docType, setDocType] = useState<UploadDocType>("bank_statement");
  const [note, setNote] = useState("");
  const [synthetic, setSynthetic] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [progress, setProgress] = useState(0);
  const [uploadError, setUploadError] = useState<unknown>(null);
  const [uploadFailed, setUploadFailed] = useState(false);
  const [uploadedBatch, setUploadedBatch] = useState<Schemas["UploadBatch"] | null>(null);
  const [activeBatchId, setActiveBatchId] = useState<string | null>(null);
  const [statusOverrides, setStatusOverrides] = useState<Record<string, Schemas["UploadBatchStatus"]>>({});

  const batchesQuery = useQuery({
    queryKey: ["upload-batches", projectId],
    queryFn: async (): Promise<Schemas["UploadBatchPage"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/uploads", {
          params: { path: { project_id: projectId } },
        }),
      ),
    enabled: projectId.length > 0,
    // Keep polling while any batch is still being processed (open → processing → imported).
    refetchInterval: (query) =>
      query.state.data?.items.some((batch) => batch.status === "open" || batch.status === "processing") ? 3000 : false,
  });

  const detailQuery = useQuery({
    queryKey: ["upload-batch", projectId, activeBatchId],
    queryFn: async (): Promise<Schemas["UploadBatch"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/uploads/{batch_id}", {
          params: { path: { project_id: projectId, batch_id: activeBatchId ?? "" } },
        }),
      ),
    enabled: projectId.length > 0 && activeBatchId !== null,
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return status === "open" || status === "processing" ? 2000 : false;
    },
  });

  useEffect(() => {
    const batch = detailQuery.data;
    if (batch === undefined) return;
    setStatusOverrides((previous) =>
      previous[batch.id] === batch.status ? previous : { ...previous, [batch.id]: batch.status },
    );
  }, [detailQuery.data]);

  useEffect(() => {
    if (!uploading) return undefined;
    setProgress(10);
    const timer = setInterval(() => setProgress((value) => (value >= 90 ? 90 : value + 10)), 250);
    return () => clearInterval(timer);
  }, [uploading]);

  const addFiles = (incoming: File[]) => {
    if (incoming.length === 0) return;
    setUploadError(null);
    setUploadFailed(false);
    setUploadedBatch(null);
    const result = validateFiles(incoming, files);
    setFiles(result.files);
    setValidationMessages(result.messages);
  };

  const handleInputChange = (event: ChangeEvent<HTMLInputElement>) => {
    const picked = event.target.files !== null ? Array.from(event.target.files) : [];
    addFiles(picked);
    event.target.value = "";
  };

  const handleDrop = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    const dropped = event.dataTransfer !== null ? Array.from(event.dataTransfer.files ?? []) : [];
    addFiles(dropped);
  };

  const removeFile = (index: number) => {
    setFiles((previous) => previous.filter((_, position) => position !== index));
  };

  const submitUpload = async () => {
    if (uploading || files.length === 0 || projectId.length === 0) return;
    setUploading(true);
    setUploadError(null);
    setUploadFailed(false);
    let succeeded = false;
    try {
      const form = buildUploadFormData(files, docType, note, synthetic);

      const batch = unwrap(
        await api.POST("/projects/{project_id}/uploads", {
          params: { path: { project_id: projectId } },
          body: form as unknown as Schemas["UploadBatchCreate"],
        }),
      );
      succeeded = true;
      setUploadedBatch(batch);
      setActiveBatchId(batch.id);
      setStatusOverrides((previous) => ({ ...previous, [batch.id]: batch.status }));
      setFiles([]);
      setValidationMessages([]);
      setProgress(100);
      await queryClient.invalidateQueries({ queryKey: ["upload-batches", projectId] });
    } catch (error) {
      // Keep the selection so the analyst can simply retry the same draft
      // instead of re-picking every file (and without creating a second batch).
      setUploadError(error);
      setUploadFailed(true);
    } finally {
      setUploading(false);
      if (!succeeded) setProgress(0);
    }
  };

  const batches = useMemo(
    () => mergeBatches(uploadedBatch, batchesQuery.data?.items ?? [], statusOverrides),
    [uploadedBatch, batchesQuery.data, statusOverrides],
  );

  const detailBatch =
    detailQuery.data ?? batches.find((batch) => batch.id === activeBatchId) ?? null;
  const today = todayIso();

  return (
    <div data-testid="page-uploads" style={{ maxWidth: 1100, margin: "0 auto" }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div>
          <Typography.Title level={3} style={{ marginBottom: 4 }}>
            私有资料上传
          </Typography.Title>
          <Typography.Text type="secondary">
            上传发行人提供的银行流水、合同、走访记录、函证等资料，作为本项目内的核查信源。
          </Typography.Text>
        </div>

        <Alert
          data-testid="local-model-notice"
          type="info"
          showIcon
          message="私有资料默认只由本地模型处理"
          description="资料存放于本机构的私有加密存储；机构未开启“允许私有资料使用云端模型”时，抽取只会路由到本地模型，不会发往云端。"
        />

        <Card title="上传新批次" size="small">
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            <div
              data-testid="upload-dropzone"
              onDragOver={(event) => event.preventDefault()}
              onDrop={handleDrop}
              style={{
                border: `1px dashed ${token.colorBorder}`,
                borderRadius: 8,
                padding: 24,
                textAlign: "center",
                background: token.colorFillQuaternary,
              }}
            >
              <Typography.Paragraph style={{ marginBottom: 8 }}>拖拽文件到此处，或</Typography.Paragraph>
              <Button data-testid="upload-pick-files" onClick={() => inputRef.current?.click()}>
                选择文件
              </Button>
              <input
                ref={inputRef}
                data-testid="upload-input"
                type="file"
                multiple
                onChange={handleInputChange}
                style={{ position: "absolute", width: 1, height: 1, opacity: 0, overflow: "hidden" }}
              />
              <Typography.Paragraph type="secondary" style={{ margin: "8px 0 0" }}>
                支持 {SUPPORTED_TYPES_LABEL}；单文件不超过 100 MiB，一次最多 {MAX_FILES} 个文件。
              </Typography.Paragraph>
            </div>

            {validationMessages.length > 0 ? (
              <Alert
                data-testid="upload-validation"
                type="warning"
                showIcon
                message="部分文件未被加入"
                description={
                  <ul style={{ margin: 0, paddingLeft: 18 }}>
                    {validationMessages.map((message) => (
                      <li key={message}>{message}</li>
                    ))}
                  </ul>
                }
              />
            ) : null}

            {files.length > 0 ? (
              <div data-testid="selected-files">
                <Typography.Text strong data-testid="selected-count">
                  已选 {files.length} 个文件
                </Typography.Text>
                <ul style={{ margin: "8px 0 0", paddingLeft: 18 }}>
                  {files.map((file, index) => (
                    <li
                      key={`${file.name}-${file.lastModified}-${index}`}
                      data-testid="selected-file"
                      data-file-name={file.name}
                    >
                      <Space size={[8, 4]} wrap>
                        <span>{file.name}</span>
                        <Typography.Text type="secondary">{formatBytes(file.size)}</Typography.Text>
                        <Button
                          type="link"
                          size="small"
                          data-testid={`remove-file-${index}`}
                          onClick={() => removeFile(index)}
                        >
                          移除
                        </Button>
                      </Space>
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}

            <Space size={[16, 12]} wrap align="center">
              <label htmlFor="upload-doc-type" style={{ display: "inline-flex", flexDirection: "column", gap: 4 }}>
                <Typography.Text>资料类型</Typography.Text>
                <select
                  id="upload-doc-type"
                  data-testid="upload-doc-type"
                  value={docType}
                  onChange={(event) => setDocType(event.target.value as UploadDocType)}
                  style={{ minWidth: 180, padding: "4px 8px", borderRadius: 6, border: "1px solid #d9d9d9" }}
                >
                  {DOC_TYPE_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </label>
              <Checkbox
                data-testid="upload-synthetic"
                checked={synthetic}
                onChange={(event) => setSynthetic(event.target.checked)}
              >
                该批次为合成数据（演示 / 评测用）
              </Checkbox>
            </Space>

            <Input.TextArea
              data-testid="upload-note"
              value={note}
              maxLength={1000}
              rows={2}
              placeholder="来源说明（例如：发行人 2025 年度银行流水，2026-01-10 由财务部提供）"
              onChange={(event) => setNote(event.target.value)}
            />

            <Space size={[16, 8]} wrap align="center">
              <Button
                type="primary"
                data-testid="upload-submit"
                disabled={uploading || files.length === 0}
                onClick={submitUpload}
              >
                {files.length > 0 ? `上传（${files.length} 个文件）` : "上传"}
              </Button>
              {uploading ? (
                <div data-testid="upload-progress" style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                  <Progress percent={progress} status="active" size="small" style={{ width: 180, margin: 0 }} />
                  <Typography.Text type="secondary">正在上传 {files.length} 个文件…</Typography.Text>
                </div>
              ) : null}
            </Space>

            {uploadedBatch !== null && !uploadFailed ? (
              <Alert
                data-testid="upload-success"
                type="success"
                showIcon
                message="上传成功"
                description={`批次已创建（${uploadedBatch.file_count} 个文件），解析与抽取将在后台异步进行。`}
              />
            ) : null}

            {uploadError !== null ? <ProblemAlert error={uploadError} /> : null}
          </Space>
        </Card>

        <Card title="上传批次" size="small">
          {batchesQuery.isPending ? (
            <div data-testid="batches-loading">
              <Skeleton active paragraph={{ rows: 3 }} />
            </div>
          ) : batchesQuery.isError ? (
            <ProblemAlert error={batchesQuery.error} />
          ) : batches.length === 0 && !uploadFailed ? (
            <Empty data-testid="batches-empty" description="暂无上传批次" />
          ) : (
            <div data-testid="batch-list">
              {uploadFailed ? (
                <div
                  data-testid="failed-upload"
                  style={{ padding: "10px 0", borderBottom: "1px solid #f0f0f0", color: "#cf1322" }}
                >
                  <Space size={[8, 4]} wrap>
                    <Typography.Text strong>上传失败（本次批次未创建）</Typography.Text>
                    <Typography.Text type="secondary">已选文件与类型均已保留，可直接重试。</Typography.Text>
                    <Button size="small" danger data-testid="retry-upload" onClick={submitUpload}>
                      重试该批次
                    </Button>
                  </Space>
                </div>
              ) : null}
              {batches.map((batch) => (
                <BatchRow
                  key={batch.id}
                  batch={batch}
                  today={today}
                  active={batch.id === activeBatchId}
                  onOpen={setActiveBatchId}
                />
              ))}
            </div>
          )}
        </Card>

        {activeBatchId !== null && detailBatch !== null ? (
          <Card
            size="small"
            title="批次详情"
            extra={
              <Button size="small" data-testid="close-batch-detail" onClick={() => setActiveBatchId(null)}>
                关闭
              </Button>
            }
          >
            <div data-testid="batch-detail">
              <Space size={[8, 8]} wrap>
                <Tag data-testid="detail-status" color={BATCH_STATUS_META[detailBatch.status].color}>
                  {BATCH_STATUS_META[detailBatch.status].label}
                </Tag>
                <Typography.Text>共 {detailBatch.file_count} 个文件</Typography.Text>
                {earliestRetention(detailBatch) !== null ? (
                  <Typography.Text type="secondary">
                    保留期至 {earliestRetention(detailBatch)}
                  </Typography.Text>
                ) : null}
                {detailBatch.note ? <Typography.Text type="secondary">来源：{detailBatch.note}</Typography.Text> : null}
              </Space>

              {detailQuery.isError ? <ProblemAlert error={detailQuery.error} /> : null}
              {detailQuery.isPending ? (
                <div style={{ marginTop: 12 }}>
                  <Skeleton active paragraph={{ rows: 3 }} />
                </div>
              ) : null}

              <div style={{ marginTop: 12 }}>
                {detailBatch.files.map((file) => {
                  const parseMeta = PARSE_STATUS_META[file.parse_status ?? "pending"];
                  return (
                    <div
                      key={file.document_id}
                      data-testid={`batch-file-${file.document_id}`}
                      style={{ padding: "8px 0", borderBottom: `1px solid ${token.colorSplit}` }}
                    >
                      <Space size={[8, 4]} wrap>
                        <Typography.Text strong>{file.title}</Typography.Text>
                        <Tag>{DOC_TYPE_LABELS[file.doc_type] ?? file.doc_type}</Tag>
                        <Tag data-testid={`file-parse-${file.document_id}`} color={parseMeta.color}>
                          {parseMeta.label}
                        </Tag>
                        <Typography.Text data-testid={`file-pages-${file.document_id}`} type="secondary">
                          {file.page_count !== null && file.page_count !== undefined
                            ? `${file.page_count} 页`
                            : "页数待统计"}
                        </Typography.Text>
                        {file.retention_until ? (
                          <Typography.Text type="secondary">保留期至 {file.retention_until}</Typography.Text>
                        ) : null}
                        {file.is_synthetic ? (
                          <Tag
                            data-testid={`file-synthetic-${file.document_id}`}
                            color="#cf1322"
                            style={{ color: "#fff", backgroundColor: "#cf1322", fontWeight: 700 }}
                          >
                            合成数据
                          </Tag>
                        ) : null}
                      </Space>
                    </div>
                  );
                })}
              </div>
            </div>
          </Card>
        ) : null}
      </Space>
    </div>
  );
}

function BatchRow({
  batch,
  today,
  active,
  onOpen,
}: {
  batch: Schemas["UploadBatch"];
  today: string;
  active: boolean;
  onOpen: (batchId: string) => void;
}) {
  const { token } = theme.useToken();
  const retention = earliestRetention(batch);
  const expiring = isRetentionExpired(retention, today);
  const syntheticData = batchIsSynthetic(batch);
  const statusMeta = BATCH_STATUS_META[batch.status];
  const docTypes = Array.from(new Set(batch.files.map((file) => DOC_TYPE_LABELS[file.doc_type] ?? file.doc_type)));

  return (
    <div
      data-testid={`batch-item-${batch.id}`}
      data-status={batch.status}
      style={{
        padding: "10px 0",
        borderBottom: `1px solid ${token.colorSplit}`,
        background: active ? token.colorPrimaryBg : undefined,
      }}
    >
      <Space size={[8, 8]} wrap>
        <Typography.Text strong>批次 {batch.id.slice(0, 8)}</Typography.Text>
        <Tag data-testid={`batch-status-${batch.id}`} color={statusMeta.color}>
          {statusMeta.label}
        </Tag>
        <Tag data-testid={`batch-file-count-${batch.id}`}>{batch.file_count} 个文件</Tag>
        {docTypes.map((label) => (
          <Tag key={label}>{label}</Tag>
        ))}
        {retention !== null ? (
          <Typography.Text
            data-testid={`batch-retention-${batch.id}`}
            type={expiring ? "danger" : "secondary"}
          >
            保留期至 {retention}
          </Typography.Text>
        ) : null}
        {expiring ? (
          <Tag
            data-testid={`expiring-badge-${batch.id}`}
            color="volcano"
            style={{ fontWeight: 700, display: "inline-block", visibility: "visible", opacity: 1 }}
          >
            即将删除
          </Tag>
        ) : null}
        {syntheticData ? (
          <Tag
            data-testid={`synthetic-badge-${batch.id}`}
            color="#cf1322"
            style={{
              color: "#fff",
              backgroundColor: "#cf1322",
              borderColor: "#cf1322",
              fontWeight: 700,
              display: "inline-block",
              visibility: "visible",
              opacity: 1,
            }}
          >
            合成数据
          </Tag>
        ) : null}
        <Typography.Text type="secondary">{formatDateTime(batch.created_at)}</Typography.Text>
        {batch.note ? <Typography.Text type="secondary">来源：{batch.note}</Typography.Text> : null}
        <Button size="small" data-testid={`open-batch-${batch.id}`} onClick={() => onOpen(batch.id)}>
          查看
        </Button>
      </Space>
    </div>
  );
}
