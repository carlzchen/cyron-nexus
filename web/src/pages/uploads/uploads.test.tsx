import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { server } from "@/test/msw/server";
import UploadsPage, { MAX_FILE_BYTES, buildUploadFormData } from "./index";
import {
  DOC_PDF_ID,
  DOC_XLSX_ID,
  EXPIRING_BATCH_ID,
  FRESH_BATCH_ID,
  HISTORY_BATCH_ID,
  OPEN_BATCH_ID,
  PROJECT_ID,
  SYNTHETIC_BATCH_ID,
  UPLOADS_URL,
  batchDetailHandler,
  batchListHandler,
  uploadBatch,
  uploadedFile,
} from "./uploads.msw";

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/projects/${PROJECT_ID}/uploads`]}>
        <Routes>
          <Route path="/projects/:id/uploads" element={<UploadsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function makeFile(name: string, type = "application/octet-stream"): File {
  return new File([`content of ${name}`], name, { type });
}

function makeFileOfSize(name: string, size: number): File {
  const file = new File(["x"], name, { type: "application/pdf" });
  Object.defineProperty(file, "size", { value: size });
  return file;
}

type User = ReturnType<typeof userEvent.setup>;

async function pickFiles(user: User, files: File[]) {
  const input = screen.getByTestId("upload-input") as HTMLInputElement;
  await user.upload(input, files);
}

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

describe("uploads page", () => {
  test("test_upload_batch_progress (AC1): shows progress, prepends the batch and moves open → processing", async () => {
    const user = userEvent.setup();
    const postGate = deferred();
    const detailGate = deferred();
    let postCalls = 0;

    const history = uploadBatch({
      id: HISTORY_BATCH_ID,
      status: "imported",
      note: "历史批次",
      created_at: "2026-10-01T08:00:00Z",
    });
    const created = uploadBatch({
      id: OPEN_BATCH_ID,
      status: "open",
      file_count: 3,
      files: [
        uploadedFile({ document_id: DOC_PDF_ID, title: "流水.pdf", mime_type: "application/pdf" }),
        uploadedFile({ document_id: DOC_XLSX_ID, title: "流水.xlsx", mime_type: "application/vnd.ms-excel" }),
        uploadedFile({
          document_id: "99999999-9999-4999-8999-999999999999",
          title: "凭证.png",
          mime_type: "image/png",
          page_count: 1,
        }),
      ],
    });
    const processing = { ...created, status: "processing" as const };

    server.use(
      batchListHandler([history]),
      http.post(UPLOADS_URL, async () => {
        postCalls += 1;
        await postGate.promise;
        return HttpResponse.json(created, { status: 202 });
      }),
      http.get(`${UPLOADS_URL}/:batchId`, async () => {
        await detailGate.promise;
        return HttpResponse.json(processing);
      }),
    );

    renderPage();
    expect(await screen.findByTestId(`batch-item-${HISTORY_BATCH_ID}`)).toBeInTheDocument();
    expect(screen.getByTestId("local-model-notice")).toHaveTextContent("私有资料默认只由本地模型处理");

    await pickFiles(user, [
      makeFile("流水.pdf", "application/pdf"),
      makeFile("流水.xlsx", "application/vnd.ms-excel"),
      makeFile("凭证.png", "image/png"),
    ]);
    expect(screen.getAllByTestId("selected-file")).toHaveLength(3);

    await user.selectOptions(screen.getByTestId("upload-doc-type"), "contract");
    await user.selectOptions(screen.getByTestId("upload-doc-type"), "bank_statement");
    expect((screen.getByTestId("upload-doc-type") as HTMLSelectElement).value).toBe("bank_statement");

    await user.click(screen.getByTestId("upload-submit"));

    // Upload progress is visible while the request is in flight.
    expect(await screen.findByTestId("upload-progress")).toBeInTheDocument();
    await waitFor(() => expect(postCalls).toBe(1));

    postGate.resolve();

    expect(await screen.findByTestId(`batch-item-${OPEN_BATCH_ID}`)).toBeInTheDocument();
    expect(screen.getByTestId("upload-success")).toHaveTextContent("上传成功");

    // The new batch sits at the top of the list and is still `open`.
    const rows = screen.getAllByTestId(/^batch-item-/);
    expect(rows[0]).toHaveAttribute("data-testid", `batch-item-${OPEN_BATCH_ID}`);
    expect(screen.getByTestId(`batch-status-${OPEN_BATCH_ID}`)).toHaveTextContent("待处理");

    detailGate.resolve();
    await waitFor(() =>
      expect(screen.getByTestId(`batch-status-${OPEN_BATCH_ID}`)).toHaveTextContent("处理中"),
    );
  });

  test("test_reject_unsupported_type (AC2): rejects an .exe locally with the supported list", async () => {
    const user = userEvent.setup();
    let postCalls = 0;
    server.use(
      batchListHandler([]),
      http.post(UPLOADS_URL, () => {
        postCalls += 1;
        return HttpResponse.json(uploadBatch(), { status: 202 });
      }),
    );

    renderPage();
    await screen.findByTestId("batches-empty");

    await pickFiles(user, [makeFile("invoice.exe", "application/x-msdownload")]);

    const warning = await screen.findByTestId("upload-validation");
    expect(warning).toHaveTextContent("不支持的文件类型：invoice.exe");
    expect(warning).toHaveTextContent("xlsx、csv、pdf、docx、jpg、png");
    expect(screen.queryAllByTestId("selected-file")).toHaveLength(0);
    expect(screen.getByTestId("upload-submit")).toBeDisabled();
    expect(postCalls).toBe(0);
  });

  test("test_synthetic_badge (AC3): renders a prominent, visible 合成数据 badge", async () => {
    const synthetic = uploadBatch({
      id: SYNTHETIC_BATCH_ID,
      status: "processing",
      files: [
        uploadedFile({ is_synthetic: true, title: "合成流水.xlsx" }),
        uploadedFile({ document_id: DOC_XLSX_ID, is_synthetic: true, title: "合成合同.pdf" }),
      ],
    });
    server.use(batchListHandler([synthetic]));

    renderPage();

    const badge = await screen.findByTestId(`synthetic-badge-${SYNTHETIC_BATCH_ID}`);
    expect(badge).toHaveTextContent("合成数据");
    expect(badge).toBeVisible();
    expect(window.getComputedStyle(badge).display).not.toBe("none");
    expect(window.getComputedStyle(badge).visibility).toBe("visible");
    expect(screen.getByTestId(`batch-item-${SYNTHETIC_BATCH_ID}`)).toContainElement(badge);
  });

  test("test_too_large_keeps_selection (AC4): 413 FILE_TOO_LARGE shows ProblemAlert and keeps the selection", async () => {
    const user = userEvent.setup();
    let postCalls = 0;
    server.use(
      batchListHandler([]),
      http.post(UPLOADS_URL, () => {
        postCalls += 1;
        return HttpResponse.json(
          {
            type: "https://nexus.local/errors/file_too_large",
            title: "FILE_TOO_LARGE",
            status: 413,
            code: "FILE_TOO_LARGE",
            detail: "单个文件超过 100 MiB",
            trace_id: "0123456789abcdef0123456789abcdef",
          },
          { status: 413 },
        );
      }),
    );

    renderPage();
    await screen.findByTestId("batches-empty");

    await pickFiles(user, [makeFile("流水.pdf", "application/pdf"), makeFile("凭证.png", "image/png")]);
    expect(screen.getAllByTestId("selected-file")).toHaveLength(2);

    await user.click(screen.getByTestId("upload-submit"));

    const alert = await screen.findByTestId("problem-alert");
    expect(within(alert).getByTestId("problem-code")).toHaveTextContent("FILE_TOO_LARGE");
    expect(within(alert).getByTestId("problem-detail")).toHaveTextContent("单个文件超过 100 MiB");
    expect(postCalls).toBe(1);

    // The other selected files stay selected so the user can retry.
    expect(screen.getAllByTestId("selected-file")).toHaveLength(2);
    expect(screen.getByTestId("upload-submit")).toBeEnabled();
  });

  test("edge case: dropping 21 files truncates to 20 and explains why", async () => {
    server.use(batchListHandler([]));
    renderPage();
    await screen.findByTestId("batches-empty");

    const files = Array.from({ length: 21 }, (_, index) => makeFile(`流水-${index}.pdf`, "application/pdf"));
    fireEvent.drop(screen.getByTestId("upload-dropzone"), { dataTransfer: { files } });

    const warning = await screen.findByTestId("upload-validation");
    expect(warning).toHaveTextContent("一次最多上传 20 个文件");
    expect(screen.getAllByTestId("selected-file")).toHaveLength(20);
    expect(screen.getByTestId("selected-count")).toHaveTextContent("已选 20 个文件");
  });

  test("edge case: a network failure keeps the draft and retries without duplicating the batch", async () => {
    const user = userEvent.setup();
    let postCalls = 0;
    const created = uploadBatch({ id: OPEN_BATCH_ID, status: "open", file_count: 1 });

    server.use(
      batchListHandler([]),
      batchDetailHandler({ ...created, status: "imported" }),
      http.post(UPLOADS_URL, () => {
        postCalls += 1;
        if (postCalls === 1) return HttpResponse.error();
        return HttpResponse.json(created, { status: 202 });
      }),
    );

    renderPage();
    await screen.findByTestId("batches-empty");

    await pickFiles(user, [makeFile("合同.pdf", "application/pdf")]);
    await user.click(screen.getByTestId("upload-submit"));

    const failed = await screen.findByTestId("failed-upload");
    expect(failed).toHaveTextContent("上传失败");
    expect(screen.getAllByTestId("selected-file")).toHaveLength(1);

    await user.click(screen.getByTestId("retry-upload"));

    await waitFor(() => expect(screen.getByTestId(`batch-item-${OPEN_BATCH_ID}`)).toBeInTheDocument());
    expect(postCalls).toBe(2);
    // Only one batch row: retrying never creates a second local batch entry.
    expect(screen.getAllByTestId(/^batch-item-/)).toHaveLength(1);
    expect(screen.queryByTestId("failed-upload")).not.toBeInTheDocument();
    expect(screen.queryAllByTestId("selected-file")).toHaveLength(0);
  });

  test("edge case: retention_until in the past is flagged 即将删除", async () => {
    const expiring = uploadBatch({
      id: EXPIRING_BATCH_ID,
      status: "imported",
      files: [uploadedFile({ retention_until: "2020-01-01" })],
    });
    const fresh = uploadBatch({
      id: FRESH_BATCH_ID,
      status: "imported",
      files: [uploadedFile({ retention_until: "2099-12-31" })],
    });
    server.use(batchListHandler([expiring, fresh]));

    renderPage();

    expect(await screen.findByTestId(`expiring-badge-${EXPIRING_BATCH_ID}`)).toHaveTextContent("即将删除");
    expect(screen.getByTestId(`batch-retention-${EXPIRING_BATCH_ID}`)).toHaveTextContent("2020-01-01");
    expect(screen.queryByTestId(`expiring-badge-${FRESH_BATCH_ID}`)).not.toBeInTheDocument();
    expect(screen.getByTestId(`batch-retention-${FRESH_BATCH_ID}`)).toHaveTextContent("2099-12-31");
  });

  test("edge case: files above 100 MiB are rejected before any request", async () => {
    const user = userEvent.setup();
    let postCalls = 0;
    server.use(
      batchListHandler([]),
      http.post(UPLOADS_URL, () => {
        postCalls += 1;
        return HttpResponse.json(uploadBatch(), { status: 202 });
      }),
    );

    renderPage();
    await screen.findByTestId("batches-empty");

    await pickFiles(user, [makeFileOfSize("超大流水.pdf", MAX_FILE_BYTES + 1)]);

    const warning = await screen.findByTestId("upload-validation");
    expect(warning).toHaveTextContent("文件过大：超大流水.pdf");
    expect(screen.queryAllByTestId("selected-file")).toHaveLength(0);
    expect(postCalls).toBe(0);
  });

  test("batch detail lists each file's parse status and page count", async () => {
    const user = userEvent.setup();
    const batch = uploadBatch({
      id: HISTORY_BATCH_ID,
      status: "imported",
      files: [
        uploadedFile({
          document_id: DOC_PDF_ID,
          title: "银行流水 2025.pdf",
          parse_status: "parsed",
          page_count: 12,
        }),
        uploadedFile({
          document_id: DOC_XLSX_ID,
          title: "合同.docx",
          doc_type: "contract",
          parse_status: "pending",
          page_count: null,
        }),
      ],
    });
    server.use(batchListHandler([batch]), batchDetailHandler(batch));

    renderPage();
    await screen.findByTestId(`batch-item-${HISTORY_BATCH_ID}`);

    await user.click(screen.getByTestId(`open-batch-${HISTORY_BATCH_ID}`));

    const detail = await screen.findByTestId("batch-detail");
    expect(within(detail).getByText("合同.docx")).toBeInTheDocument();
    expect(within(detail).getByTestId(`file-parse-${DOC_PDF_ID}`)).toHaveTextContent("已解析");
    expect(within(detail).getByTestId(`file-pages-${DOC_PDF_ID}`)).toHaveTextContent("12 页");
    expect(within(detail).getByTestId(`file-parse-${DOC_XLSX_ID}`)).toHaveTextContent("待解析");
    expect(within(detail).getByTestId(`file-pages-${DOC_XLSX_ID}`)).toHaveTextContent("页数待统计");
    expect(within(detail).getByText("共 2 个文件")).toBeInTheDocument();
  });

  test("rejects an unsupported type mixed into an otherwise valid selection", async () => {
    const user = userEvent.setup();
    server.use(batchListHandler([]));
    renderPage();
    await screen.findByTestId("batches-empty");

    await pickFiles(user, [makeFile("流水.pdf", "application/pdf"), makeFile("script.exe")]);

    expect(await screen.findByTestId("upload-validation")).toHaveTextContent("script.exe");
    expect(screen.getAllByTestId("selected-file")).toHaveLength(1);
  });

  test("buildUploadFormData sends every file plus doc_type, note and is_synthetic", () => {
    const form = buildUploadFormData(
      [makeFile("流水.pdf", "application/pdf"), makeFile("凭证.png", "image/png")],
      "bank_statement",
      "  发行人财务部提供  ",
      false,
    );

    const files = form.getAll("files") as File[];
    expect(files).toHaveLength(2);
    expect(files.map((file) => file.name)).toEqual(["流水.pdf", "凭证.png"]);
    expect(form.get("doc_type")).toBe("bank_statement");
    expect(form.get("note")).toBe("发行人财务部提供");
    expect(form.get("is_synthetic")).toBe("false");
  });
});
