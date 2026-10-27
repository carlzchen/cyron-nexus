import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, vi } from "vitest";
import { auth, type Schemas } from "@/api/client";
import { server } from "@/test/msw/server";
import ExportsPage from "./index";
import {
  EXPORT_PROJECT_ID,
  REVIEWER_USER_ID,
  exportDetailHandler,
  exportListHandler,
  exportManifestHandler,
  makeExport,
  makeItem,
  makeManifest,
  makeProblem,
  meHandler,
  projectMembersHandler,
  reviewerMember,
} from "./exports.msw";

function renderExportsPage(projectId: string = EXPORT_PROJECT_ID) {
  auth.set("test-token");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/projects/${projectId}/exports`]}>
        <Routes>
          <Route path="/projects/:id/exports" element={<ExportsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function openDetail(record: Schemas["Export"]) {
  const user = userEvent.setup({ delay: null });
  await user.click(await screen.findByTestId(`export-detail-${record.id}`));
  await screen.findByTestId("export-detail-drawer");
  return user;
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("ExportsPage", () => {
  test("reviewers can inspect a generated draft item before approval", async () => {
    const record = makeExport({ id: "d5000000-0000-4000-8000-000000000003", status: "awaiting_approval" });
    const item = makeItem({ code: "5-12-1-1", status: "generated" });
    server.use(meHandler(["reviewer"]), projectMembersHandler([reviewerMember]), exportListHandler([record]), exportDetailHandler(record), exportManifestHandler(makeManifest({ items: [item], download_url: null })), http.get("/api/v1/projects/:project_id/exports/:export_id/items/:code/preview", () => HttpResponse.json({ code: item.code, title: "草稿项目", text: "待核查的内容", truncated: false, images_omitted: true })));
    renderExportsPage();
    const user = await openDetail(record);
    await user.click(await screen.findByTestId("preview-item-5-12-1-1"));
    expect(await screen.findByTestId("export-preview-content")).toHaveTextContent("待核查的内容");
    expect(screen.getByText("原文件包含图像，本预览不显示图像。")).toBeInTheDocument();
    expect(screen.getByTestId("manifest-download-button")).toBeDisabled();
  });

  test("a manifest without download permission explains why the download is unavailable", async () => {
    const record = makeExport({ id: "d5000000-0000-4000-8000-000000000002", status: "awaiting_approval" });
    server.use(exportListHandler([record]), exportDetailHandler(record), exportManifestHandler(makeManifest({ download_url: null })));
    renderExportsPage();
    await openDetail(record);
    expect(await screen.findByTestId("manifest-download-button")).toBeDisabled();
    expect(screen.getByTestId("manifest-download-countdown")).toHaveTextContent("正式底稿需批准后由项目复核人下载");
  });

  test("AC1: lists exports newest first, with status tags and approve only on awaiting_approval", async () => {
    const pending = makeExport({
      id: "d3000000-0000-4000-8000-000000000001",
      status: "pending",
      created_at: "2026-10-24T08:00:00Z",
    });
    const awaiting = makeExport({
      id: "d3000000-0000-4000-8000-000000000002",
      status: "awaiting_approval",
      created_at: "2026-10-25T08:00:00Z",
    });
    const approved = makeExport({
      id: "d3000000-0000-4000-8000-000000000003",
      status: "approved",
      created_at: "2026-10-26T08:00:00Z",
    });

    server.use(
      exportListHandler([awaiting, pending, approved]),
      projectMembersHandler([reviewerMember]),
    );
    renderExportsPage();

    await waitFor(() => expect(screen.getAllByTestId(/^export-row-/)).toHaveLength(3));
    const rows = screen.getAllByTestId(/^export-row-/);
    expect(rows[0]).toHaveTextContent("已批准");
    expect(rows[1]).toHaveTextContent("待批准");
    expect(rows[2]).toHaveTextContent("待生成");

    expect(await screen.findByTestId(`approve-export-${awaiting.id}`)).toBeInTheDocument();
    expect(within(rows[0]).queryByRole("button", { name: "批准导出" })).toBeNull();
    expect(within(rows[2]).queryByRole("button", { name: "批准导出" })).toBeNull();
  });

  test("AC2: approving requires a reason, calls approveExport and removes the button", async () => {
    let current = makeExport({
      id: "d4000000-0000-4000-8000-000000000001",
      status: "awaiting_approval",
    });
    let approveBody: Schemas["ReasonBody"] | null = null;

    server.use(
      http.get("/api/v1/projects/:project_id/exports", () =>
        HttpResponse.json({ items: [current], page: 1, size: 20, total: 1 }),
      ),
      http.get("/api/v1/projects/:project_id/exports/:export_id", () => HttpResponse.json(current)),
      http.post(new RegExp("/api/v1/projects/[^/]+/exports/[^/]+:approve$"), async ({ request }) => {
        approveBody = (await request.json()) as Schemas["ReasonBody"];
        current = {
          ...current,
          status: "approved",
          approved_by: REVIEWER_USER_ID,
          approved_at: "2026-10-26T09:00:00Z",
        };
        return HttpResponse.json(current);
      }),
      projectMembersHandler([reviewerMember]),
    );
    renderExportsPage();

    const user = userEvent.setup({ delay: null });
    await user.click(await screen.findByTestId(`approve-export-${current.id}`));
    const modal = await screen.findByTestId("approve-export-modal");

    await user.click(screen.getByTestId("approve-export-submit"));
    expect(await within(modal).findByTestId("approve-export-validation")).toHaveTextContent(
      "请填写批准理由",
    );
    expect(approveBody).toBeNull();

    await user.type(within(modal).getByTestId("approve-export-reason"), "复核通过，同意导出");
    await user.click(screen.getByTestId("approve-export-submit"));

    await waitFor(() =>
      expect(screen.getByTestId(`export-row-${current.id}`)).toHaveTextContent("已批准"),
    );
    expect(screen.queryByTestId(`approve-export-${current.id}`)).toBeNull();
    expect(approveBody).toEqual({ reason: "复核通过，同意导出" });
  });

  test("AC3: items are sorted by code and every status/reason cell explains its outcome", async () => {
    const record = makeExport({
      id: "d5000000-0000-4000-8000-000000000001",
      status: "approved",
    });
    const manual = makeItem({
      code: "5-12-14-2",
      title: "重大合同",
      status: "manual_required",
      reason: "缺少合同扫描件",
      object_key: null,
      sha256: null,
      sort_order: 3,
    });
    const notApplicable = makeItem({
      code: "5-12-1-1",
      title: "发行人基本情况",
      status: "not_applicable",
      reason: "本项目不适用",
      object_key: null,
      sha256: null,
      sort_order: 1,
    });
    const generated = makeItem({
      code: "5-12-1-2",
      title: "营业执照",
      status: "generated",
      reason: null,
      object_key: "5-12-1-2.docx",
      sha256: "b".repeat(64),
      sort_order: 2,
    });

    server.use(
      exportListHandler([record]),
      exportDetailHandler(record),
      exportManifestHandler(makeManifest({ items: [manual, generated, notApplicable] })),
    );
    renderExportsPage();
    await openDetail(record);

    expect(await screen.findByTestId("export-item-status-5-12-14-2")).toHaveTextContent("需人工补充");
    expect(screen.getByTestId("export-item-reason-5-12-14-2")).toHaveTextContent("缺少合同扫描件");
    expect(screen.getByTestId("export-item-status-5-12-1-1")).toHaveTextContent("不适用");
    expect(screen.getByTestId("export-item-reason-5-12-1-1")).toHaveTextContent("本项目不适用");
    expect(screen.getByTestId("export-item-status-5-12-1-2")).toHaveTextContent("已生成");
    expect(screen.getByTestId("export-item-reason-5-12-1-2")).toHaveTextContent("5-12-1-2.docx");

    const titles = screen.getAllByTestId(/^export-item-title-/).map((node) => node.getAttribute("data-testid"));
    expect(titles).toEqual([
      "export-item-title-5-12-1-1",
      "export-item-title-5-12-1-2",
      "export-item-title-5-12-14-2",
    ]);

    for (const code of ["5-12-14-2", "5-12-1-1", "5-12-1-2"]) {
      expect(screen.getByTestId(`export-item-reason-${code}`).textContent?.trim()).not.toBe("");
    }
  });

  test("AC4: manifest 409 EXPORT_NOT_READY renders ProblemAlert with code and detail", async () => {
    const record = makeExport({
      id: "d6000000-0000-4000-8000-000000000001",
      status: "pending",
    });

    server.use(
      exportListHandler([record]),
      exportDetailHandler(record),
      http.get("/api/v1/projects/:project_id/exports/:export_id/manifest", () =>
        HttpResponse.json(makeProblem("EXPORT_NOT_READY", 409, "底稿包还没生成完成"), { status: 409 }),
      ),
    );
    renderExportsPage();
    await openDetail(record);

    const manifestCard = await screen.findByTestId("manifest-card");
    expect(await within(manifestCard).findByTestId("problem-code")).toHaveTextContent("EXPORT_NOT_READY");
    expect(within(manifestCard).getByTestId("problem-detail")).toHaveTextContent("底稿包还没生成完成");
    expect(screen.getByTestId("page-exports")).toBeInTheDocument();
    expect(screen.getByTestId("export-detail-drawer")).toBeInTheDocument();
  });

  test("edge case: empty list says there are no exports yet and offers the create entry", async () => {
    server.use(exportListHandler([], 0));
    renderExportsPage();

    expect(await screen.findByTestId("exports-empty")).toHaveTextContent("还没有底稿包");
    expect(screen.getByTestId("create-export-empty")).toBeInTheDocument();
    expect(screen.getByTestId("create-export-open")).toBeInTheDocument();
    expect(screen.queryByText(/未发现/)).toBeNull();
  });

  test("edge case: a very long item title wraps instead of breaking the table", async () => {
    const record = makeExport({
      id: "d7000000-0000-4000-8000-000000000001",
      status: "approved",
    });
    const longTitle = "非常长的目录项标题".repeat(20);
    const item = makeItem({ code: "5-12-14-3", title: longTitle });

    server.use(
      exportListHandler([record]),
      exportDetailHandler(record),
      exportManifestHandler(makeManifest({ items: [item] })),
    );
    renderExportsPage();
    await openDetail(record);

    const title = await screen.findByTestId("export-item-title-5-12-14-3");
    expect(title).toHaveTextContent(longTitle);
    expect(title).toHaveStyle({ whiteSpace: "normal", wordBreak: "break-word" });
    expect(title.style.overflowWrap).toBe("anywhere");
  });

  test("edge case: an expired download URL is re-requested before opening", async () => {
    const record = makeExport({
      id: "d8000000-0000-4000-8000-000000000001",
      status: "approved",
    });
    const now = 1_800_000_000_000;
    let manifestCalls = 0;
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(now);
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);

    server.use(
      exportListHandler([record]),
      exportDetailHandler(record),
      http.get("/api/v1/projects/:project_id/exports/:export_id/manifest", () => {
        manifestCalls += 1;
        return HttpResponse.json(
          makeManifest({ download_url: `https://example.test/exports/archive-${manifestCalls}.zip` }),
        );
      }),
    );
    renderExportsPage();
    await openDetail(record);

    const button = await screen.findByTestId("manifest-download-button");
    expect(manifestCalls).toBe(1);
    expect(screen.getByTestId("manifest-download-countdown")).toHaveTextContent("下载地址剩余");

    nowSpy.mockReturnValue(now + 61_000);
    fireEvent.click(button);

    await waitFor(() => expect(manifestCalls).toBe(2));
    await waitFor(() =>
      expect(openSpy).toHaveBeenCalledWith(
        "https://example.test/exports/archive-2.zip",
        "_blank",
        "noopener,noreferrer",
      ),
    );
  });

  test("edge case: an analyst never sees the approve button, even for awaiting_approval", async () => {
    const record = makeExport({
      id: "d9000000-0000-4000-8000-000000000001",
      status: "awaiting_approval",
    });

    server.use(meHandler(["analyst"]), exportListHandler([record]));
    renderExportsPage();

    expect(await screen.findByTestId(`export-row-${record.id}`)).toHaveTextContent("待批准");
    expect(await screen.findByTestId("exports-viewer-roles")).toHaveTextContent("analyst");
    expect(screen.queryByTestId(`approve-export-${record.id}`)).toBeNull();
    expect(screen.queryByRole("button", { name: "批准导出" })).toBeNull();
  });
});
