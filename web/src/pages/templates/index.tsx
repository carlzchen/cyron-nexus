/** Page: templates — built-in and org-specific document templates (plan-m2m4 T42). */
import { useState } from "react";
import type { ChangeEvent } from "react";
import {
  Alert,
  Button,
  Card,
  Input,
  Modal,
  Popconfirm,
  Space,
  Table,
  Tag,
  Typography,
} from "antd";
import type { TableProps } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap, type Schemas } from "@/api/client";
import { ProblemAlert } from "@/components";
import { translate, useI18n, type Locale } from "@/i18n";

export const TEMPLATES_QUERY_KEY = ["templates"] as const;

/** contracts/openapi.yaml#/components/schemas/TemplateUpload: docx ≤ 20 MiB. */
export const MAX_TEMPLATE_BYTES = 20 * 1024 * 1024;

const DOCX_EXTENSION = ".docx";

/** Message keys (not copy): render through `t()` so every display language works. */
const KIND_LABELS: Record<Schemas["TemplateKind"], string> = {
  sac_ipo: "templates.kind_sac_ipo",
  cicpa_1323: "templates.kind_cicpa_1323",
  kyb_ubo: "templates.kind_kyb_ubo",
  generic_dd: "templates.kind_generic_dd",
  wolfsberg_kyc: "templates.kind_wolfsberg_kyc",
  big4_kyc: "templates.kind_big4_kyc",
  custom: "templates.kind_custom",
};

const STATUS_LABELS: Record<Schemas["Template"]["status"], string> = {
  draft: "templates.status_draft",
  validated: "templates.status_validated",
  disabled: "templates.status_disabled",
};

const STATUS_COLORS: Record<Schemas["Template"]["status"], string> = {
  draft: "default",
  validated: "success",
  disabled: "default",
};

export type PlaceholderError = { placeholder: string; message: string };

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null ? (value as Record<string, unknown>) : null;
}

/**
 * Extract per-placeholder errors from a 422 TEMPLATE_INVALID problem.
 *
 * The task contract uses `{placeholder, message}` (TemplateDefinitionError); the
 * shared Problem schema types `errors` as `{loc, msg}` (FieldError), so accept
 * both shapes and keep the UI resilient.
 */
export function parsePlaceholderErrors(error: unknown): PlaceholderError[] {
  const record = asRecord(error);
  if (!record || !Array.isArray(record.errors)) return [];

  const parsed: PlaceholderError[] = [];
  for (const raw of record.errors) {
    const item = asRecord(raw);
    if (!item) continue;
    if (typeof item.placeholder === "string" && typeof item.message === "string") {
      parsed.push({ placeholder: item.placeholder, message: item.message });
      continue;
    }
    if (typeof item.msg === "string") {
      const loc = Array.isArray(item.loc)
        ? item.loc.filter((part): part is string => typeof part === "string")
        : [];
      parsed.push({ placeholder: loc.join(".") || "mapping", message: item.msg });
    }
  }
  return parsed;
}

/** Matches both docxtpl syntaxes we may receive: item["5-12-14"].body and item.5-12-14.body. */
const ITEM_PLACEHOLDER = /^item(?:\.([0-9a-z_-]+)|\[["']([0-9a-z_-]+)["']\])\.([a-z_]+)$/;

/** YAML single-quoted scalar: single quotes are escaped by doubling them. */
function yamlScalar(value: string): string {
  return `'${value.replace(/'/g, "''")}'`;
}

/** Item codes carried by a template's placeholders, in first-seen order, without duplicates. */
export function itemCodesFromPlaceholders(placeholders: string[]): string[] {
  const codes: string[] = [];
  const seen = new Set<string>();
  for (const placeholder of placeholders) {
    const expression = placeholder.replace(/^\{\{\s*/, "").replace(/\s*\}\}$/, "").trim();
    const match = ITEM_PLACEHOLDER.exec(expression);
    const code = match?.[1] ?? match?.[2];
    if (!code || seen.has(code)) continue;
    seen.add(code);
    codes.push(code);
  }
  return codes;
}

/**
 * Starter mapping YAML generated from a built-in template's placeholders.
 *
 * The backend (`services/agent/.../template-mapping.schema.json`) expects
 * `code/kind/name/version/items[]`, where each item's `body` is the exact docxtpl
 * placeholder `item["<code>"].body`; `status`/`reason` are generated from `code`
 * and global placeholders such as `project.title` are not catalogue items.
 */
export function starterMapping(
  template: Pick<Schemas["Template"], "code" | "kind" | "name" | "placeholders">,
  locale: Locale = "zh-CN",
): string {
  const codes = itemCodesFromPlaceholders(template.placeholders);
  const lines = [
    translate(locale, "templates.mapping_comment_generated", { code: template.code }),
    translate(locale, "templates.mapping_comment_hint"),
    `code: ${yamlScalar(template.code)}`,
    `kind: ${yamlScalar(template.kind)}`,
    `name: ${yamlScalar(template.name)}`,
    "version: '1.0.0'",
  ];

  if (codes.length === 0) {
    lines.push("items: []");
  } else {
    lines.push("items:");
    codes.forEach((code, index) => {
      lines.push(
        `  - code: ${yamlScalar(code)}`,
        `    title: ${yamlScalar(translate(locale, "templates.mapping_item_title", { code }))}`,
        "    source: manual",
        "    when_missing: manual_required",
        `    sort_order: ${(index + 1) * 10}`,
        `    body: ${yamlScalar(`item["${code}"].body`)}`,
      );
    });
  }

  return `${lines.join("\n")}\n`;
}

function downloadMapping(template: Schemas["Template"], locale: Locale = "zh-CN"): void {
  const text = starterMapping(template, locale);
  const blob = new Blob([text], { type: "application/yaml;charset=utf-8" });
  const canUseObjectUrl = typeof URL.createObjectURL === "function";
  const href = canUseObjectUrl
    ? URL.createObjectURL(blob)
    : `data:application/yaml;charset=utf-8,${encodeURIComponent(text)}`;

  const anchor = document.createElement("a");
  anchor.href = href;
  anchor.download = `${template.code}-mapping.yaml`;
  anchor.click();
  if (canUseObjectUrl) URL.revokeObjectURL(href);
}

function isDocxFile(name: string): boolean {
  return name.toLowerCase().endsWith(DOCX_EXTENSION);
}

function formatSize(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)} KiB`;
  return `${bytes} B`;
}

type UploadInput = { file: File; mapping: string; code: string; name: string };

function sanitizeFilename(name: string): string {
  const base = name.replace(/[\\/\r\n"]/g, "_").slice(0, 200);
  return base || "template.docx";
}

async function readFileBytes(file: File, locale: Locale): Promise<Uint8Array> {
  const buffer = await new Promise<ArrayBuffer>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (reader.result instanceof ArrayBuffer) resolve(reader.result);
      else reject(new Error(translate(locale, "templates.error_read_file")));
    };
    reader.onerror = () =>
      reject(reader.error ?? new Error(translate(locale, "templates.error_read_file")));
    reader.readAsArrayBuffer(file);
  });
  return new Uint8Array(buffer);
}

/**
 * Encode the multipart body ourselves.
 *
 * `FormData` is not interchangeable between jsdom and undici (the test
 * environment), so passing it through `Request` degrades to text/plain. A
 * pre-built multipart body with an explicit boundary works in browsers and in
 * the jsdom/undici test environment alike.
 */
async function encodeTemplateMultipart(
  input: UploadInput,
  locale: Locale,
): Promise<{ body: Uint8Array; contentType: string }> {
  const boundary = `----nexus-template-${Math.random().toString(16).slice(2)}`;
  const encoder = new TextEncoder();
  const chunks: Uint8Array[] = [];
  const text = (value: string) => chunks.push(encoder.encode(value));

  text(`--${boundary}\r\n`);
  text(
    `Content-Disposition: form-data; name="file"; filename="${sanitizeFilename(input.file.name)}"\r\n`,
  );
  text(`Content-Type: ${input.file.type || "application/octet-stream"}\r\n\r\n`);
  chunks.push(await readFileBytes(input.file, locale));
  text("\r\n");

  const fields = [
    ["mapping", input.mapping],
    ["code", input.code],
    ["name", input.name],
  ] as const;
  for (const [name, value] of fields) {
    text(`--${boundary}\r\nContent-Disposition: form-data; name="${name}"\r\n\r\n${value}\r\n`);
  }
  text(`--${boundary}--\r\n`);

  const total = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
  const body = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    body.set(chunk, offset);
    offset += chunk.length;
  }
  return { body, contentType: `multipart/form-data; boundary=${boundary}` };
}

function UploadTemplateModal({
  open,
  onClose,
  onUploaded,
}: {
  open: boolean;
  onClose: () => void;
  onUploaded: () => void;
}) {
  const { t, locale } = useI18n();
  const [file, setFile] = useState<File | null>(null);
  const [mapping, setMapping] = useState("");
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [localError, setLocalError] = useState<string | null>(null);
  const [placeholderErrors, setPlaceholderErrors] = useState<PlaceholderError[]>([]);
  const [problem, setProblem] = useState<unknown>(null);

  const upload = useMutation({
    mutationFn: async (input: UploadInput): Promise<Schemas["Template"]> => {
      const { body, contentType } = await encodeTemplateMultipart(input, locale);
      return unwrap(
        await api.POST("/templates", {
          body: {
            // The generated multipart schema types `file` as a binary string;
            // the actual bytes are in the hand-built body below.
            file: input.file.name,
            mapping: input.mapping,
            code: input.code,
            name: input.name,
          },
          headers: { "Content-Type": contentType },
          bodySerializer: () => body,
        }),
      );
    },
    onSuccess: () => {
      reset();
      onUploaded();
      onClose();
    },
    onError: (error) => {
      setPlaceholderErrors(parsePlaceholderErrors(error));
      setProblem(error);
    },
  });

  function reset(): void {
    setFile(null);
    setMapping("");
    setCode("");
    setName("");
    setLocalError(null);
    setPlaceholderErrors([]);
    setProblem(null);
    upload.reset();
  }

  const close = () => {
    reset();
    onClose();
  };

  const onFileChange = (event: ChangeEvent<HTMLInputElement>) => {
    const next = event.target.files?.[0] ?? null;
    if (next && !isDocxFile(next.name)) {
      setFile(null);
      setLocalError(t("templates.error_docx_only"));
      event.target.value = "";
      return;
    }
    setFile(next);
    setLocalError(null);
  };

  const submit = () => {
    setProblem(null);
    setPlaceholderErrors([]);

    if (!file) {
      if (!localError) setLocalError(t("templates.error_file_required"));
      return;
    }
    if (!isDocxFile(file.name)) {
      setLocalError(t("templates.error_docx_only"));
      return;
    }
    if (file.size > MAX_TEMPLATE_BYTES) {
      setLocalError(t("templates.error_too_large", { size: formatSize(file.size) }));
      return;
    }
    if (!mapping.trim()) {
      setLocalError(t("templates.error_mapping_required"));
      return;
    }
    if (!/^[a-z0-9_]{2,40}$/.test(code.trim())) {
      setLocalError(t("templates.error_code_invalid"));
      return;
    }
    if (!name.trim() || name.trim().length > 200) {
      setLocalError(t("templates.error_name_required"));
      return;
    }

    setLocalError(null);
    upload.mutate({ file, mapping, code: code.trim(), name: name.trim() });
  };

  return (
    <Modal
      title={t("templates.modal_title")}
      open={open}
      onCancel={close}
      width={760}
      data-testid="template-upload-modal"
      footer={
        <Space>
          <Button onClick={close}>{t("templates.cancel")}</Button>
          <Button
            type="primary"
            onClick={submit}
            loading={upload.isPending}
            data-testid="template-upload-submit"
          >
            {t("templates.upload_submit")}
          </Button>
        </Space>
      }
    >
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
          {t("templates.intro_prefix")}
          <Typography.Text code>{"{{ ... }}"}</Typography.Text>
          {t("templates.intro_suffix")}
        </Typography.Paragraph>

        <div>
          <Typography.Text strong>{t("templates.step_file")}</Typography.Text>
          <div style={{ marginTop: 8 }}>
            <input
              type="file"
              accept=".docx"
              data-testid="template-file-input"
              onChange={onFileChange}
            />
          </div>
          {file ? (
            <Typography.Text type="secondary" data-testid="template-file-name">
              {t("templates.selected_file", { name: file.name, size: formatSize(file.size) })}
            </Typography.Text>
          ) : null}
        </div>

        <div>
          <Typography.Text strong>{t("templates.step_mapping")}</Typography.Text>
          <Input.TextArea
            style={{ marginTop: 8 }}
            rows={10}
            data-testid="template-mapping-input"
            value={mapping}
            onChange={(event) => setMapping(event.target.value)}
            placeholder={"items:\n  - code: 5-12-1-1\n    source: fact_query\n    when_missing: manual_required"}
          />
        </div>

        <Space size="middle" wrap>
          <div>
            <Typography.Text strong>{t("templates.step_code")}</Typography.Text>
            <Input
              style={{ marginTop: 8, width: 220 }}
              data-testid="template-code-input"
              value={code}
              onChange={(event) => setCode(event.target.value)}
              placeholder={t("templates.code_placeholder")}
            />
          </div>
          <div>
            <Typography.Text strong>{t("templates.step_name")}</Typography.Text>
            <Input
              style={{ marginTop: 8, width: 320 }}
              data-testid="template-name-input"
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder={t("templates.name_placeholder")}
            />
          </div>
        </Space>

        {localError ? (
          <Alert data-testid="template-local-error" type="error" showIcon message={localError} />
        ) : null}

        {placeholderErrors.length > 0 ? (
          <Alert
            data-testid="template-invalid"
            type="error"
            showIcon
            message={t("templates.invalid_title")}
            description={
              <ul data-testid="template-invalid-errors" style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                {placeholderErrors.map((item, index) => (
                  <li key={`${item.placeholder}-${index}`} data-testid="template-error-item">
                    <Typography.Text code>{item.placeholder}</Typography.Text>
                    {t("templates.error_item_separator")}
                    {item.message}
                  </li>
                ))}
              </ul>
            }
          />
        ) : (
          <ProblemAlert error={problem} />
        )}
      </Space>
    </Modal>
  );
}

export default function TemplatesPage() {
  const queryClient = useQueryClient();
  const { t, locale } = useI18n();
  const [uploading, setUploading] = useState(false);

  const list = useQuery({
    queryKey: TEMPLATES_QUERY_KEY,
    queryFn: async (): Promise<Schemas["TemplatePage"]> =>
      unwrap(await api.GET("/templates", { params: { query: {} } })),
  });

  const remove = useMutation({
    mutationFn: async (id: string): Promise<void> => {
      const result = await api.DELETE("/templates/{template_id}", {
        params: { path: { template_id: id } },
      });
      if (result.error !== undefined) throw result.error;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: TEMPLATES_QUERY_KEY }),
  });

  const columns: TableProps<Schemas["Template"]>["columns"] = [
    {
      title: t("templates.col_template"),
      dataIndex: "name",
      render: (_, record) => (
        <div data-testid="template-row">
          <Typography.Text strong>{record.name}</Typography.Text>
          <div>
            <Typography.Text type="secondary">{record.code}</Typography.Text>
          </div>
        </div>
      ),
    },
    {
      title: t("templates.col_source"),
      dataIndex: "is_builtin",
      render: (isBuiltin: boolean) =>
        isBuiltin ? (
          <Tag color="blue" data-testid="builtin-tag">
            {t("templates.tag_builtin")}
          </Tag>
        ) : (
          <Tag color="purple" data-testid="org-tag">
            {t("templates.tag_org")}
          </Tag>
        ),
    },
    {
      title: t("templates.col_kind"),
      dataIndex: "kind",
      render: (kind: Schemas["TemplateKind"]) => t(KIND_LABELS[kind] ?? kind),
    },
    {
      title: t("templates.col_version"),
      dataIndex: "version",
      render: (version: number) => <span data-testid="template-version">v{version}</span>,
    },
    {
      title: t("templates.col_status"),
      dataIndex: "status",
      render: (status: Schemas["Template"]["status"]) => (
        <Tag data-testid="template-status" color={STATUS_COLORS[status] ?? "default"}>
          {t(STATUS_LABELS[status] ?? status)}
        </Tag>
      ),
    },
    {
      title: t("templates.col_placeholders"),
      dataIndex: "placeholders",
      render: (placeholders: string[]) =>
        placeholders.length === 0 ? (
          <Tag color="warning" data-testid="no-placeholders">
            {t("templates.no_placeholders")}
          </Tag>
        ) : (
          <span data-testid="placeholder-count">{placeholders.length}</span>
        ),
    },
    {
      title: t("templates.col_actions"),
      key: "actions",
      render: (_, record) => (
        <Space>
          {record.is_builtin ? (
            <Button
              size="small"
              data-testid={`download-mapping-${record.code}`}
              onClick={() => downloadMapping(record, locale)}
            >
              {t("templates.download_mapping")}
            </Button>
          ) : (
            <Popconfirm
              title={t("templates.confirm_title")}
              description={t("templates.confirm_desc")}
              okText={t("templates.confirm_ok")}
              cancelText={t("templates.cancel")}
              onConfirm={() => remove.mutate(record.id)}
            >
              <Button danger size="small" data-testid={`delete-template-${record.code}`}>
                {t("templates.delete")}
              </Button>
            </Popconfirm>
          )}
        </Space>
      ),
    },
  ];

  return (
    <div data-testid="page-templates">
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Space style={{ width: "100%", justifyContent: "space-between" }}>
          <div>
            <Typography.Title level={3} style={{ margin: 0 }}>
              {t("templates.title")}
            </Typography.Title>
            <Typography.Text type="secondary">{t("templates.subtitle")}</Typography.Text>
          </div>
          <Button type="primary" data-testid="upload-template-button" onClick={() => setUploading(true)}>
            {t("templates.upload")}
          </Button>
        </Space>

        <ProblemAlert error={list.error} />
        <ProblemAlert error={remove.error} />

        <Card>
          <Table<Schemas["Template"]>
            rowKey="id"
            data-testid="templates-table"
            loading={list.isLoading}
            columns={columns}
            dataSource={list.data?.items ?? []}
            pagination={false}
          />
        </Card>
      </Space>

      <UploadTemplateModal
        open={uploading}
        onClose={() => setUploading(false)}
        onUploaded={() => {
          void queryClient.invalidateQueries({ queryKey: TEMPLATES_QUERY_KEY });
        }}
      />
    </div>
  );
}
