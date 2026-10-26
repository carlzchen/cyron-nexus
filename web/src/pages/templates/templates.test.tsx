import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { auth } from "@/api/client";
import TemplatesPage, {
  MAX_TEMPLATE_BYTES,
  itemCodesFromPlaceholders,
  parsePlaceholderErrors,
  starterMapping,
} from "@/pages/templates";
import { server } from "@/test/msw/server";
import {
  customTemplate,
  defaultTemplates,
  listTemplatesHandler,
  sacIpoTemplate,
  templateInvalidHandler,
  templatePage,
  templateServer,
  templatesListHandler,
  yamlSyntaxProblem,
} from "./templates.msw";

function renderTemplates() {
  auth.set("test-token");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <TemplatesPage />
    </QueryClientProvider>,
  );
}

function makeFile(name: string, size: number, type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"): File {
  const file = new File(["x"], name, { type });
  Object.defineProperty(file, "size", { value: size });
  return file;
}

const MAPPING = [
  "items:",
  "  - code: 1-1-4",
  "    body: '{{ item.1-1-4.body }}'",
  "    status: '{{ item.1-1-4.status }}'",
].join("\n");

async function openUploadForm() {
  const user = userEvent.setup({ delay: null });
  await user.click(screen.getByTestId("upload-template-button"));
  await screen.findByTestId("template-upload-modal");
  return user;
}

function selectFile(file: File) {
  fireEvent.change(screen.getByTestId("template-file-input"), { target: { files: [file] } });
}

function fillForm(options: { mapping?: string; code?: string; name?: string } = {}) {
  fireEvent.change(screen.getByTestId("template-mapping-input"), {
    target: { value: options.mapping ?? MAPPING },
  });
  fireEvent.change(screen.getByTestId("template-code-input"), {
    target: { value: options.code ?? "org_two" },
  });
  fireEvent.change(screen.getByTestId("template-name-input"), {
    target: { value: options.name ?? "机构模板二" },
  });
}

describe("templates list", () => {
  test("test_builtin_cannot_delete", async () => {
    server.use(listTemplatesHandler);
    renderTemplates();

    const rows = await screen.findAllByTestId("template-row");
    expect(rows).toHaveLength(5);
    expect(screen.getAllByTestId("builtin-tag")).toHaveLength(4);
    expect(screen.getAllByTestId("org-tag")).toHaveLength(1);

    // Built-in templates are labelled and expose no delete action.
    for (const code of ["sac_ipo", "cicpa_1323", "kyb_ubo", "generic_dd"]) {
      expect(screen.queryByTestId(`delete-template-${code}`)).not.toBeInTheDocument();
    }
    expect(screen.getByTestId("delete-template-org_dd_v2")).toBeInTheDocument();

    // Version / status / placeholder count are visible for each row.
    expect(screen.getAllByText("已校验（validated）")).toHaveLength(5);
    expect(screen.getAllByTestId("placeholder-count")[0]).toHaveTextContent("3");
  });

  test("deletes a custom template after confirmation", async () => {
    const { handlers, state } = templateServer();
    server.use(...handlers);
    renderTemplates();

    await screen.findAllByTestId("template-row");
    const user = userEvent.setup({ delay: null });
    await user.click(screen.getByTestId("delete-template-org_dd_v2"));
    await user.click(await screen.findByText("确认删除"));

    await waitFor(() => {
      expect(screen.queryByTestId("delete-template-org_dd_v2")).not.toBeInTheDocument();
    });
    expect(screen.getAllByTestId("template-row")).toHaveLength(4);
    expect(state.items).toHaveLength(4);
  });

  test("marks a template with no placeholders with a warning", async () => {
    server.use(templatesListHandler([{ ...customTemplate, placeholders: [] }]));
    renderTemplates();

    expect(await screen.findByTestId("no-placeholders")).toHaveTextContent("无占位符");
  });

  test("downloads a mapping starter for a built-in template", async () => {
    server.use(listTemplatesHandler);
    const downloads: { href: string; name: string }[] = [];
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        downloads.push({ href: this.href, name: this.download });
      });

    try {
      renderTemplates();
      await screen.findAllByTestId("template-row");
      const user = userEvent.setup({ delay: null });
      await user.click(screen.getByTestId("download-mapping-sac_ipo"));

      expect(downloads).toHaveLength(1);
      expect(downloads[0].name).toBe("sac_ipo-mapping.yaml");
      const text = decodeURIComponent(downloads[0].href);
      expect(text).toContain("code: 'sac_ipo'");
      expect(text).toContain('body: \'item["5-12-14"].body\'');
    } finally {
      clickSpy.mockRestore();
    }
  });
});

describe("template upload", () => {
  test("test_invalid_placeholder_errors", async () => {
    server.use(templatesListHandler(), templateInvalidHandler());
    renderTemplates();

    await screen.findAllByTestId("template-row");
    const user = await openUploadForm();
    selectFile(makeFile("template.docx", 1024));
    fillForm({ code: "org_missing", name: "缺映射模板" });
    await user.click(screen.getByTestId("template-upload-submit"));

    const invalid = await screen.findByTestId("template-invalid");
    expect(invalid).toHaveTextContent("{{ item.5-12-14.body }}");
    expect(invalid).toHaveTextContent("占位符未在映射 YAML 中定义");
    expect(screen.getAllByTestId("template-error-item")).toHaveLength(2);

    // The modal stays open and every field keeps its value.
    expect(screen.getByTestId("template-upload-modal")).toBeInTheDocument();
    expect(screen.getByTestId("template-mapping-input")).toHaveValue(MAPPING);
    expect(screen.getByTestId("template-code-input")).toHaveValue("org_missing");
    expect(screen.getByTestId("template-name-input")).toHaveValue("缺映射模板");
    expect(screen.getByTestId("template-file-name")).toHaveTextContent("template.docx");
  });

  test("test_upload_adds_version", async () => {
    const { handlers, uploads } = templateServer();
    server.use(...handlers);
    renderTemplates();

    await screen.findAllByTestId("template-row");
    const user = await openUploadForm();
    selectFile(makeFile("template.docx", 2048));
    fillForm();
    await user.click(screen.getByTestId("template-upload-submit"));

    // The list is refetched after 201 and shows the new custom template.
    await waitFor(() => expect(uploads).toHaveLength(1));
    await screen.findByText("机构模板二");
    expect(uploads[0]).toMatchObject({
      code: "org_two",
      name: "机构模板二",
      mapping: MAPPING,
      fileName: "template.docx",
    });
    expect(screen.getByText("org_two")).toBeInTheDocument();

    const newRow = screen.getByText("org_two").closest("tr");
    expect(newRow).not.toBeNull();
    expect(newRow).toHaveTextContent("v1");
    expect(newRow).toHaveTextContent("validated");
  });

  test("saves a template with no placeholders and shows a warning", async () => {
    const { handlers } = templateServer();
    server.use(...handlers);
    renderTemplates();

    await screen.findAllByTestId("template-row");
    const user = await openUploadForm();
    selectFile(makeFile("empty.docx", 512));
    fillForm({ mapping: "items: []\n", code: "org_empty", name: "空模板" });
    await user.click(screen.getByTestId("template-upload-submit"));

    const name = await screen.findByText("空模板");
    const row = name.closest("tr");
    expect(row).not.toBeNull();
    expect(row).toHaveTextContent("无占位符");
    expect(row).toHaveTextContent("validated");
  });

  test("test_oversize_blocked", async () => {
    const { handlers, uploads } = templateServer();
    server.use(...handlers);
    renderTemplates();

    await screen.findAllByTestId("template-row");
    const user = await openUploadForm();
    selectFile(makeFile("huge.docx", 30 * 1024 * 1024));
    fillForm();
    await user.click(screen.getByTestId("template-upload-submit"));

    expect(await screen.findByTestId("template-local-error")).toHaveTextContent("文件过大");
    expect(uploads).toHaveLength(0);
  });

  test("rejects non-docx files before sending a request", async () => {
    const { handlers, uploads } = templateServer();
    server.use(...handlers);
    renderTemplates();

    await screen.findAllByTestId("template-row");
    const user = await openUploadForm();

    selectFile(makeFile("template.pdf", 1024, "application/pdf"));
    expect(await screen.findByTestId("template-local-error")).toHaveTextContent(
      "仅支持 .docx 文件（.doc、.pdf 等格式不支持）",
    );

    selectFile(makeFile("legacy.doc", 1024, "application/msword"));
    expect(screen.getByTestId("template-local-error")).toHaveTextContent("仅支持 .docx 文件");

    fillForm();
    await user.click(screen.getByTestId("template-upload-submit"));
    expect(await screen.findByTestId("template-local-error")).toHaveTextContent("仅支持 .docx 文件");
    expect(uploads).toHaveLength(0);
  });

  test("shows the first backend message on a YAML syntax error", async () => {
    server.use(templatesListHandler(), templateInvalidHandler(yamlSyntaxProblem));
    renderTemplates();

    await screen.findAllByTestId("template-row");
    const user = await openUploadForm();
    selectFile(makeFile("template.docx", 1024));
    fillForm();
    await user.click(screen.getByTestId("template-upload-submit"));

    const invalid = await screen.findByTestId("template-invalid");
    expect(invalid).toHaveTextContent("YAML 解析失败：第 3 行缺少冒号");
    expect(screen.getByTestId("template-upload-modal")).toBeInTheDocument();
  });
});

describe("parsePlaceholderErrors", () => {
  test("accepts both TemplateDefinitionError and FieldError shapes", () => {
    expect(
      parsePlaceholderErrors({
        errors: [
          { placeholder: "{{ item.a.body }}", message: "未映射" },
          { loc: ["item", "b"], msg: "重复占位符" },
        ],
      }),
    ).toEqual([
      { placeholder: "{{ item.a.body }}", message: "未映射" },
      { placeholder: "item.b", message: "重复占位符" },
    ]);

    expect(parsePlaceholderErrors({ detail: "no errors" })).toEqual([]);
    expect(parsePlaceholderErrors(null)).toEqual([]);
  });
});

describe("starterMapping", () => {
  test("produces a mapping starter with the template-mapping schema fields", () => {
    const text = starterMapping(sacIpoTemplate);

    expect(text).toContain("code: 'sac_ipo'");
    expect(text).toContain("kind: 'sac_ipo'");
    expect(text).toContain("name: '中证协首次公开发行底稿模板'");
    expect(text).toContain("version: '1.0.0'");
    expect(text).toContain("  - code: '5-12-1-1'");
    expect(text).toContain("    sort_order: 10");
    expect(text).toContain("  - code: '5-12-14'");
    expect(text).toContain("    sort_order: 20");
    expect(text).toContain('    body: \'item["5-12-14"].body\'');
    // Global placeholders are rendered from project/manifest, not catalogue items.
    expect(text).not.toContain("project.title");
    // Never emit an unquoted Jinja expression as a YAML value.
    expect(text).not.toMatch(/:\s*\{\{/);
  });

  test("reads bracket placeholders returned by the backend and de-duplicates item codes", () => {
    const text = starterMapping({
      ...sacIpoTemplate,
      placeholders: [
        "project.title",
        "manifest.template_version",
        'item["5-12-14"].body',
        'item["5-12-14"].status',
        'item["ubo-owners"].body',
      ],
    });

    expect(text.match(/^ {2}- code: /gm)).toHaveLength(2);
    expect(text).toContain('body: \'item["5-12-14"].body\'');
    expect(text).toContain('body: \'item["ubo-owners"].body\'');
    expect(text).not.toContain("project.title");
  });

  test("an empty placeholder list still yields an empty items list", () => {
    const text = starterMapping({ ...sacIpoTemplate, placeholders: [] });
    expect(text).toContain("items: []");
    expect(text).not.toContain("  - code:");
  });
});

describe("itemCodesFromPlaceholders", () => {
  test("accepts dotted, bracketed and braced forms", () => {
    expect(
      itemCodesFromPlaceholders([
        "{{ item.5-12-14.body }}",
        'item["5-12-14"].status',
        "{{ item['1-1-4'].body }}",
        "project.title",
        'item["5-12-14"].reason',
      ]),
    ).toEqual(["5-12-14", "1-1-4"]);
  });
});

describe("page defaults", () => {
  test("the 20 MiB limit is used for the client-side check", () => {
    expect(MAX_TEMPLATE_BYTES).toBe(20 * 1024 * 1024);
    // A 30 MiB docx is over the contract limit while a 1 MiB file is not.
    expect(30 * 1024 * 1024).toBeGreaterThan(MAX_TEMPLATE_BYTES);
    expect(1024).toBeLessThan(MAX_TEMPLATE_BYTES);
  });

  test("default fixtures contain 4 built-ins and 1 custom template", () => {
    expect(defaultTemplates.filter((item) => item.is_builtin)).toHaveLength(4);
    expect(defaultTemplates.filter((item) => !item.is_builtin)).toHaveLength(1);
    expect(templatePage(defaultTemplates).total).toBe(5);
  });
});
