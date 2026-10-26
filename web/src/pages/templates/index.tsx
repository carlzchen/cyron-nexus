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

export const TEMPLATES_QUERY_KEY = ["templates"] as const;

/** contracts/openapi.yaml#/components/schemas/TemplateUpload: docx ≤ 20 MiB. */
export const MAX_TEMPLATE_BYTES = 20 * 1024 * 1024;

const DOCX_EXTENSION = ".docx";

const KIND_LABELS: Record<Schemas["TemplateKind"], string> = {
  sac_ipo: "中证协底稿",
  cicpa_1323: "审计 1323",
  kyb_ubo: "KYB 受益所有人",
  generic_dd: "通用尽调",
  custom: "机构自定义",
};

const STATUS_LABELS: Record<Schemas["Template"]["status"], string> = {
  draft: "草稿（draft）",
  validated: "已校验（validated）",
  disabled: "已停用（disabled）",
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
): string {
  const codes = itemCodesFromPlaceholders(template.placeholders);
  const lines = [
    `# 从内置模板 ${template.code} 的占位符生成的 mapping 起点`,
    "# 字段说明见 services/agent/src/nexus_agent/templates/README.md；请补齐 title / source / when_missing / table。",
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
        `    title: ${yamlScalar(`${code}（请补充标题）`)}`,
        "    source: manual",
        "    when_missing: manual_required",
        `    sort_order: ${(index + 1) * 10}`,
        `    body: ${yamlScalar(`item["${code}"].body`)}`,
      );
    });
  }

  return `${lines.join("\n")}\n`;
}

function downloadMapping(template: Schemas["Template"]): void {
  const text = starterMapping(template);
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

async function readFileBytes(file: File): Promise<Uint8Array> {
  const buffer = await new Promise<ArrayBuffer>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (reader.result instanceof ArrayBuffer) resolve(reader.result);
      else reject(new Error("无法读取文件内容"));
    };
    reader.onerror = () => reject(reader.error ?? new Error("无法读取文件内容"));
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
  chunks.push(await readFileBytes(input.file));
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
  const [file, setFile] = useState<File | null>(null);
  const [mapping, setMapping] = useState("");
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [localError, setLocalError] = useState<string | null>(null);
  const [placeholderErrors, setPlaceholderErrors] = useState<PlaceholderError[]>([]);
  const [problem, setProblem] = useState<unknown>(null);

  const upload = useMutation({
    mutationFn: async (input: UploadInput): Promise<Schemas["Template"]> => {
      const { body, contentType } = await encodeTemplateMultipart(input);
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
      setLocalError("仅支持 .docx 文件（.doc、.pdf 等格式不支持）");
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
      if (!localError) setLocalError("请选择 docx 文件");
      return;
    }
    if (!isDocxFile(file.name)) {
      setLocalError("仅支持 .docx 文件（.doc、.pdf 等格式不支持）");
      return;
    }
    if (file.size > MAX_TEMPLATE_BYTES) {
      setLocalError(`文件过大：${formatSize(file.size)}，最大支持 20 MiB`);
      return;
    }
    if (!mapping.trim()) {
      setLocalError("请填写映射 YAML");
      return;
    }
    if (!/^[a-z0-9_]{2,40}$/.test(code.trim())) {
      setLocalError("code 只能使用小写字母、数字和下划线，长度 2–40");
      return;
    }
    if (!name.trim() || name.trim().length > 200) {
      setLocalError("请填写模板名称（最多 200 字）");
      return;
    }

    setLocalError(null);
    upload.mutate({ file, mapping, code: code.trim(), name: name.trim() });
  };

  return (
    <Modal
      title="上传机构模板"
      open={open}
      onCancel={close}
      width={760}
      data-testid="template-upload-modal"
      footer={
        <Space>
          <Button onClick={close}>取消</Button>
          <Button
            type="primary"
            onClick={submit}
            loading={upload.isPending}
            data-testid="template-upload-submit"
          >
            上传并校验
          </Button>
        </Space>
      }
    >
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
          模板为 docx（docxtpl 占位符 <Typography.Text code>{"{{ ... }}"}</Typography.Text>
          ），映射为 YAML（目录编号 → 数据查询/规则 → 输出格式），单文件不超过 20 MiB。
        </Typography.Paragraph>

        <div>
          <Typography.Text strong>1. 选择 docx 文件</Typography.Text>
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
              已选择：{file.name}（{formatSize(file.size)}）
            </Typography.Text>
          ) : null}
        </div>

        <div>
          <Typography.Text strong>2. 映射 YAML</Typography.Text>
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
            <Typography.Text strong>3. 模板 code</Typography.Text>
            <Input
              style={{ marginTop: 8, width: 220 }}
              data-testid="template-code-input"
              value={code}
              onChange={(event) => setCode(event.target.value)}
              placeholder="例如 org_dd_v2"
            />
          </div>
          <div>
            <Typography.Text strong>4. 模板名称</Typography.Text>
            <Input
              style={{ marginTop: 8, width: 320 }}
              data-testid="template-name-input"
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="例如 本机构尽调报告模板"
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
            message="模板定义校验未通过（TEMPLATE_INVALID）"
            description={
              <ul data-testid="template-invalid-errors" style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                {placeholderErrors.map((item, index) => (
                  <li key={`${item.placeholder}-${index}`} data-testid="template-error-item">
                    <Typography.Text code>{item.placeholder}</Typography.Text>：{item.message}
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
      title: "模板",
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
      title: "来源",
      dataIndex: "is_builtin",
      render: (isBuiltin: boolean) =>
        isBuiltin ? (
          <Tag color="blue" data-testid="builtin-tag">
            内置
          </Tag>
        ) : (
          <Tag color="purple" data-testid="org-tag">
            本机构
          </Tag>
        ),
    },
    {
      title: "类型",
      dataIndex: "kind",
      render: (kind: Schemas["TemplateKind"]) => KIND_LABELS[kind] ?? kind,
    },
    {
      title: "版本",
      dataIndex: "version",
      render: (version: number) => <span data-testid="template-version">v{version}</span>,
    },
    {
      title: "状态",
      dataIndex: "status",
      render: (status: Schemas["Template"]["status"]) => (
        <Tag data-testid="template-status" color={STATUS_COLORS[status] ?? "default"}>
          {STATUS_LABELS[status] ?? status}
        </Tag>
      ),
    },
    {
      title: "占位符数",
      dataIndex: "placeholders",
      render: (placeholders: string[]) =>
        placeholders.length === 0 ? (
          <Tag color="warning" data-testid="no-placeholders">
            无占位符
          </Tag>
        ) : (
          <span data-testid="placeholder-count">{placeholders.length}</span>
        ),
    },
    {
      title: "操作",
      key: "actions",
      render: (_, record) => (
        <Space>
          {record.is_builtin ? (
            <Button
              size="small"
              data-testid={`download-mapping-${record.code}`}
              onClick={() => downloadMapping(record)}
            >
              下载 mapping
            </Button>
          ) : (
            <Popconfirm
              title="停用该模板？"
              description="已导出的底稿包不受影响。"
              okText="确认删除"
              cancelText="取消"
              onConfirm={() => remove.mutate(record.id)}
            >
              <Button danger size="small" data-testid={`delete-template-${record.code}`}>
                删除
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
              底稿模板
            </Typography.Title>
            <Typography.Text type="secondary">
              内置 4 个模板对所有机构可用；本机构可上传自己的 docx + 映射 YAML。
            </Typography.Text>
          </div>
          <Button type="primary" data-testid="upload-template-button" onClick={() => setUploading(true)}>
            上传模板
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
