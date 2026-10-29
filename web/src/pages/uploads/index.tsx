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
import { translate, useI18n } from "@/i18n";
import type { MessageKey } from "@/i18n/messages";

export const MAX_FILES = 20;
export const MAX_FILE_BYTES = 100 * 1024 * 1024;
export const SUPPORTED_EXTENSIONS = ["xlsx", "csv", "pdf", "docx", "jpg", "jpeg", "png"] as const;

type UploadDocType = Schemas["UploadBatchCreate"]["doc_type"];

/** Translator shape accepted by the helpers below (matches `useI18n().t`). */
type Translate = (key: MessageKey, vars?: Record<string, string | number>) => string;

/** zh-CN fallback keeps the exported helpers usable outside a provider. */
const zhTranslate: Translate = (key, vars) => translate("zh-CN", key, vars);

const DOC_TYPE_OPTIONS: { value: UploadDocType; labelKey: MessageKey }[] = [
  { value: "bank_statement", labelKey: "uploads.doc_bank_statement" },
  { value: "contract", labelKey: "uploads.doc_contract" },
  { value: "visit_record", labelKey: "uploads.doc_visit_record" },
  { value: "confirmation", labelKey: "uploads.doc_confirmation" },
  { value: "other", labelKey: "uploads.doc_other" },
];

/** doc_type → message key; callers translate at render time. */
export const DOC_TYPE_LABELS: Record<string, MessageKey> = Object.fromEntries(
  DOC_TYPE_OPTIONS.map((option) => [option.value, option.labelKey]),
);

const BATCH_STATUS_META: Record<Schemas["UploadBatchStatus"], { labelKey: MessageKey; color: string }> = {
  open: { labelKey: "uploads.status_open", color: "default" },
  processing: { labelKey: "uploads.status_processing", color: "processing" },
  imported: { labelKey: "uploads.status_imported", color: "success" },
  failed: { labelKey: "uploads.status_failed", color: "error" },
};

const PARSE_STATUS_META: Record<Schemas["ParseStatus"], { labelKey: MessageKey; color: string }> = {
  pending: { labelKey: "uploads.parse_pending", color: "default" },
  parsing: { labelKey: "uploads.parse_parsing", color: "processing" },
  parsed: { labelKey: "uploads.parse_parsed", color: "success" },
  partial: { labelKey: "uploads.parse_partial", color: "warning" },
  failed: { labelKey: "uploads.parse_failed", color: "error" },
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
export function validateFiles(
  incoming: File[],
  existing: File[] = [],
  t: Translate = zhTranslate,
): FileValidation {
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
  const separator = t("uploads.list_separator");
  const messages: string[] = [];
  if (unsupported.length > 0) {
    messages.push(
      t("uploads.invalid_type", {
        names: unsupported.join(separator),
        types: t("uploads.supported_types"),
      }),
    );
  }
  if (tooLarge.length > 0) {
    messages.push(t("uploads.too_large", { names: tooLarge.join(separator) }));
  }
  if (truncated) {
    messages.push(t("uploads.too_many", { max: MAX_FILES }));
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
  const { t } = useI18n();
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
    const result = validateFiles(incoming, files, t);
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
            {t("uploads.title")}
          </Typography.Title>
          <Typography.Text type="secondary">{t("uploads.subtitle")}</Typography.Text>
        </div>

        <Alert
          data-testid="local-model-notice"
          type="info"
          showIcon
          message={t("uploads.local_model_title")}
          description={t("uploads.local_model_desc")}
        />

        <Card title={t("uploads.new_batch")} size="small">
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
              <Typography.Paragraph style={{ marginBottom: 8 }}>{t("uploads.dropzone_hint")}</Typography.Paragraph>
              <Button data-testid="upload-pick-files" onClick={() => inputRef.current?.click()}>
                {t("uploads.pick_files")}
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
                {t("uploads.limits", { types: t("uploads.supported_types"), max: MAX_FILES })}
              </Typography.Paragraph>
            </div>

            {validationMessages.length > 0 ? (
              <Alert
                data-testid="upload-validation"
                type="warning"
                showIcon
                message={t("uploads.invalid_title")}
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
                  {t("uploads.selected_count", { count: files.length })}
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
                          {t("uploads.remove")}
                        </Button>
                      </Space>
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}

            <Space size={[16, 12]} wrap align="center">
              <label htmlFor="upload-doc-type" style={{ display: "inline-flex", flexDirection: "column", gap: 4 }}>
                <Typography.Text>{t("uploads.doc_type_label")}</Typography.Text>
                <select
                  id="upload-doc-type"
                  data-testid="upload-doc-type"
                  value={docType}
                  onChange={(event) => setDocType(event.target.value as UploadDocType)}
                  style={{ minWidth: 180, padding: "4px 8px", borderRadius: 6, border: "1px solid #d9d9d9" }}
                >
                  {DOC_TYPE_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {t(option.labelKey)}
                    </option>
                  ))}
                </select>
              </label>
              <Checkbox
                data-testid="upload-synthetic"
                checked={synthetic}
                onChange={(event) => setSynthetic(event.target.checked)}
              >
                {t("uploads.synthetic_checkbox")}
              </Checkbox>
            </Space>

            <Input.TextArea
              data-testid="upload-note"
              value={note}
              maxLength={1000}
              rows={2}
              placeholder={t("uploads.note_placeholder")}
              onChange={(event) => setNote(event.target.value)}
            />

            <Space size={[16, 8]} wrap align="center">
              <Button
                type="primary"
                data-testid="upload-submit"
                disabled={uploading || files.length === 0}
                onClick={submitUpload}
              >
                {files.length > 0 ? t("uploads.submit_count", { count: files.length }) : t("uploads.submit")}
              </Button>
              {uploading ? (
                <div data-testid="upload-progress" style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                  <Progress percent={progress} status="active" size="small" style={{ width: 180, margin: 0 }} />
                  <Typography.Text type="secondary">
                    {t("uploads.uploading", { count: files.length })}
                  </Typography.Text>
                </div>
              ) : null}
            </Space>

            {uploadedBatch !== null && !uploadFailed ? (
              <Alert
                data-testid="upload-success"
                type="success"
                showIcon
                message={t("uploads.success_title")}
                description={t("uploads.success_desc", { count: uploadedBatch.file_count })}
              />
            ) : null}

            {uploadError !== null ? <ProblemAlert error={uploadError} /> : null}
          </Space>
        </Card>

        <Card title={t("uploads.batches_title")} size="small">
          {batchesQuery.isPending ? (
            <div data-testid="batches-loading">
              <Skeleton active paragraph={{ rows: 3 }} />
            </div>
          ) : batchesQuery.isError ? (
            <ProblemAlert error={batchesQuery.error} />
          ) : batches.length === 0 && !uploadFailed ? (
            <Empty data-testid="batches-empty" description={t("uploads.batches_empty")} />
          ) : (
            <div data-testid="batch-list">
              {uploadFailed ? (
                <div
                  data-testid="failed-upload"
                  style={{
                    padding: "10px 0",
                    borderBottom: `1px solid ${token.colorSplit}`,
                    color: token.colorError,
                  }}
                >
                  <Space size={[8, 4]} wrap>
                    <Typography.Text strong>{t("uploads.failed_title")}</Typography.Text>
                    <Typography.Text type="secondary">{t("uploads.failed_desc")}</Typography.Text>
                    <Button size="small" danger data-testid="retry-upload" onClick={submitUpload}>
                      {t("uploads.retry")}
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
            title={t("uploads.detail_title")}
            extra={
              <Button size="small" data-testid="close-batch-detail" onClick={() => setActiveBatchId(null)}>
                {t("uploads.close")}
              </Button>
            }
          >
            <div data-testid="batch-detail">
              <Space size={[8, 8]} wrap>
                <Tag data-testid="detail-status" color={BATCH_STATUS_META[detailBatch.status].color}>
                  {t(BATCH_STATUS_META[detailBatch.status].labelKey)}
                </Tag>
                <Typography.Text>{t("uploads.file_count", { count: detailBatch.file_count })}</Typography.Text>
                {earliestRetention(detailBatch) !== null ? (
                  <Typography.Text type="secondary">
                    {t("uploads.retention_until", { date: earliestRetention(detailBatch) ?? "" })}
                  </Typography.Text>
                ) : null}
                {detailBatch.note ? (
                  <Typography.Text type="secondary">
                    {t("uploads.source", { note: detailBatch.note })}
                  </Typography.Text>
                ) : null}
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
                        <Tag>{t(DOC_TYPE_LABELS[file.doc_type] ?? file.doc_type)}</Tag>
                        <Tag data-testid={`file-parse-${file.document_id}`} color={parseMeta.color}>
                          {t(parseMeta.labelKey)}
                        </Tag>
                        <Typography.Text data-testid={`file-pages-${file.document_id}`} type="secondary">
                          {file.page_count !== null && file.page_count !== undefined
                            ? t("uploads.pages", { count: file.page_count })
                            : t("uploads.pages_pending")}
                        </Typography.Text>
                        {file.retention_until ? (
                          <Typography.Text type="secondary">
                            {t("uploads.retention_until", { date: file.retention_until })}
                          </Typography.Text>
                        ) : null}
                        {file.is_synthetic ? (
                          <Tag
                            data-testid={`file-synthetic-${file.document_id}`}
                            color="#cf1322"
                            style={{ color: "#fff", backgroundColor: "#cf1322", fontWeight: 700 }}
                          >
                            {t("uploads.synthetic_badge")}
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
  const { t } = useI18n();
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
        <Typography.Text strong>{t("uploads.batch_label", { id: batch.id.slice(0, 8) })}</Typography.Text>
        <Tag data-testid={`batch-status-${batch.id}`} color={statusMeta.color}>
          {t(statusMeta.labelKey)}
        </Tag>
        <Tag data-testid={`batch-file-count-${batch.id}`}>
          {t("uploads.batch_file_count", { count: batch.file_count })}
        </Tag>
        {docTypes.map((label) => (
          <Tag key={label}>{t(label)}</Tag>
        ))}
        {retention !== null ? (
          <Typography.Text
            data-testid={`batch-retention-${batch.id}`}
            type={expiring ? "danger" : "secondary"}
          >
            {t("uploads.retention_until", { date: retention })}
          </Typography.Text>
        ) : null}
        {expiring ? (
          <Tag
            data-testid={`expiring-badge-${batch.id}`}
            color="volcano"
            style={{ fontWeight: 700, display: "inline-block", visibility: "visible", opacity: 1 }}
          >
            {t("uploads.expiring")}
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
            {t("uploads.synthetic_badge")}
          </Tag>
        ) : null}
        <Typography.Text type="secondary">{formatDateTime(batch.created_at)}</Typography.Text>
        {batch.note ? (
          <Typography.Text type="secondary">{t("uploads.source", { note: batch.note })}</Typography.Text>
        ) : null}
        <Button size="small" data-testid={`open-batch-${batch.id}`} onClick={() => onOpen(batch.id)}>
          {t("uploads.open")}
        </Button>
      </Space>
    </div>
  );
}
