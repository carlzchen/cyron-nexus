import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { auth, type Schemas } from "@/api/client";
import SettingsPage from "@/pages/settings";
import { server } from "@/test/msw/server";
import {
  auditId,
  createSettingsMock,
  makeAuditLog,
  makeAuditLogs,
  meHandler,
} from "./settings.msw";

function renderSettings(roles: Schemas["Role"][]) {
  auth.set("test-token");
  server.use(meHandler(roles));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <SettingsPage />
    </QueryClientProvider>,
  );
}

async function openAdminForm() {
  const user = userEvent.setup({ delay: null });
  renderSettings(["org_admin"]);
  await screen.findByTestId("settings-form");
  return user;
}

function localDateTime(iso: string): string {
  const date = new Date(iso);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`;
}

describe("permissions", () => {
  test("AC2: analyst sees 403 FORBIDDEN and no settings form", async () => {
    renderSettings(["analyst", "reviewer"]);

    expect(await screen.findByTestId("settings-forbidden")).toBeInTheDocument();
    expect(screen.getByTestId("settings-forbidden-code")).toHaveTextContent("FORBIDDEN");
    expect(screen.queryByTestId("settings-form")).not.toBeInTheDocument();
    expect(screen.queryByTestId("settings-audit-section")).not.toBeInTheDocument();
  });
});

describe("policy form", () => {
  test("AC1: turning the cloud switch off requires a reason and writes an audit row", async () => {
    const mock = createSettingsMock({ settings: { allow_cloud_llm_for_private: true } });
    server.use(...mock.handlers);
    const user = await openAdminForm();

    const toggle = screen.getByTestId("cloud-toggle");
    expect(toggle).toHaveAttribute("aria-checked", "true");

    // Turning the switch off is the safe direction: no second confirmation.
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    // Saving without a reason must be blocked before any PATCH is sent.
    await user.click(screen.getByTestId("settings-save"));
    expect(await screen.findByTestId("reason-error")).toHaveTextContent("请填写变更理由");
    expect(mock.patchBodies).toHaveLength(0);

    await user.type(screen.getByTestId("change-reason"), "合规评估未通过，保持关闭");
    await user.click(screen.getByTestId("settings-save"));

    await waitFor(() => expect(mock.patchBodies).toHaveLength(1));
    expect(mock.patchBodies[0]).toMatchObject({
      allow_cloud_llm_for_private: false,
      private_retention_days: 180,
      reason: "合规评估未通过，保持关闭",
    });

    expect(await screen.findByTestId("settings-save-success")).toBeInTheDocument();
    expect(mock.logs).toHaveLength(1);
    const log = mock.logs[0];
    expect(log.action).toBe("allow_cloud_llm_for_private");
    expect(log.result).toBe("ok");

    // The audit table was invalidated and refetched after the save.
    const actionCell = await screen.findByText("allow_cloud_llm_for_private");
    const row = actionCell.closest("tr");
    expect(row).not.toBeNull();
    expect(within(row as HTMLElement).getByTestId("audit-result-ok")).toHaveTextContent("成功");
    expect(within(row as HTMLElement).getByText(log.actor)).toBeInTheDocument();
    expect(await screen.findByTestId("audit-total")).toHaveTextContent("共 1 条");
  }, 30_000);

  test("AC3: invalid JSON blocks the save and points at the error position", async () => {
    const mock = createSettingsMock();
    server.use(...mock.handlers);
    const user = await openAdminForm();

    await user.type(screen.getByTestId("change-reason"), "调整阈值");
    fireEvent.change(screen.getByTestId("threshold-editor"), {
      target: { value: '{"CN-01": {"min_ratio": }}' },
    });
    await user.click(screen.getByTestId("settings-save"));

    const error = await screen.findByTestId("threshold-error");
    expect(error).toHaveTextContent("JSON 格式错误");
    expect(error).toHaveTextContent(/第 1 行第 \d+ 列/);
    expect(mock.patchBodies).toHaveLength(0);
  }, 30_000);

  test("threshold overrides are schema-checked, not just JSON-parsed", async () => {
    const mock = createSettingsMock();
    server.use(...mock.handlers);
    const user = await openAdminForm();

    await user.type(screen.getByTestId("change-reason"), "调整阈值");
    fireEvent.change(screen.getByTestId("threshold-editor"), {
      target: { value: '{"CN-01": {"min_ratio": 0.05}}' },
    });
    await user.click(screen.getByTestId("settings-save"));

    expect(await screen.findByTestId("threshold-error")).toHaveTextContent(
      "CN-01.min_ratio 的值必须是字符串",
    );
    expect(mock.patchBodies).toHaveLength(0);
  }, 30_000);

  test("edge: enabling cloud LLM asks for a second confirmation first", async () => {
    const mock = createSettingsMock();
    server.use(...mock.handlers);
    const user = await openAdminForm();

    const toggle = screen.getByTestId("cloud-toggle");
    expect(toggle).toHaveAttribute("aria-checked", "false");

    await user.click(toggle);
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("数据会离开本机")).toBeInTheDocument();
    expect(within(dialog).getByText(/发送到云端模型厂商/)).toBeInTheDocument();
    // The switch does not flip until the confirmation is accepted.
    expect(toggle).toHaveAttribute("aria-checked", "false");

    await user.click(within(dialog).getByTestId("cloud-confirm-cancel"));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(toggle).toHaveAttribute("aria-checked", "false");

    await user.click(toggle);
    const secondDialog = await screen.findByRole("dialog");
    await user.click(within(secondDialog).getByTestId("cloud-confirm-ok"));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(toggle).toHaveAttribute("aria-checked", "true");
  }, 30_000);

  test("edge: retention days outside 1–3650 are rejected before submit", async () => {
    const mock = createSettingsMock();
    server.use(...mock.handlers);
    const user = await openAdminForm();

    const retention = screen.getByTestId("retention-input");
    await user.type(screen.getByTestId("change-reason"), "调整保留期");

    fireEvent.change(retention, { target: { value: "0" } });
    await user.click(screen.getByTestId("settings-save"));
    expect(await screen.findByTestId("retention-error")).toHaveTextContent("1–3650");
    expect(mock.patchBodies).toHaveLength(0);

    fireEvent.change(retention, { target: { value: "3651" } });
    await user.click(screen.getByTestId("settings-save"));
    expect(await screen.findByTestId("retention-error")).toHaveTextContent("1–3650");
    expect(mock.patchBodies).toHaveLength(0);

    // The upper boundary itself is valid.
    fireEvent.change(retention, { target: { value: "3650" } });
    await user.click(screen.getByTestId("settings-save"));
    await waitFor(() => expect(mock.patchBodies).toHaveLength(1));
    expect(mock.patchBodies[0]).toMatchObject({ private_retention_days: 3650 });
  }, 30_000);
});

describe("audit log", () => {
  test("AC4: filtering 200 rows by result=denied only shows denied rows and paginates", async () => {
    const logs = makeAuditLogs(200, 140);
    const mock = createSettingsMock({ logs });
    server.use(...mock.handlers);
    const user = await openAdminForm();

    expect(await screen.findByTestId("audit-total")).toHaveTextContent("共 200 条");
    await waitFor(() => expect(mock.auditRequests.length).toBeGreaterThan(0));

    await user.selectOptions(screen.getByTestId("audit-result-filter"), "denied");
    await user.click(screen.getByTestId("audit-filter-apply"));

    await waitFor(() => {
      const last = mock.auditRequests.at(-1);
      expect(last?.get("result")).toBe("denied");
      expect(last?.get("page")).toBe("1");
    });
    expect(await screen.findByTestId("audit-total")).toHaveTextContent("共 140 条");
    await waitFor(() => expect(screen.getAllByTestId("audit-result-denied")).toHaveLength(20));
    expect(screen.queryAllByTestId("audit-result-ok")).toHaveLength(0);

    // Page 2 holds the next 20 denied rows (indices 139…120 come first when
    // sorted newest-first, so 119 starts page 2).
    expect(screen.queryByText("audit-action-119")).not.toBeInTheDocument();
    await user.click(screen.getByTitle("2"));
    await waitFor(() => {
      const last = mock.auditRequests.at(-1);
      expect(last?.get("result")).toBe("denied");
      expect(last?.get("page")).toBe("2");
    });
    expect(await screen.findByText("audit-action-119")).toBeInTheDocument();
    expect(screen.getAllByTestId("audit-result-denied")).toHaveLength(20);
    expect(screen.queryAllByTestId("audit-result-ok")).toHaveLength(0);
  }, 30_000);

  test("filters by action and time range", async () => {
    const logs = [
      makeAuditLog({
        id: auditId(11),
        action: "export_sac",
        result: "ok",
        created_at: "2026-10-26T01:00:00Z",
      }),
      makeAuditLog({
        id: auditId(12),
        action: "allow_cloud_llm_for_private",
        result: "ok",
        created_at: "2026-10-26T02:00:00Z",
      }),
      makeAuditLog({
        id: auditId(13),
        action: "allow_cloud_llm_for_private",
        result: "denied",
        created_at: "2026-10-26T03:00:00Z",
      }),
    ];
    const mock = createSettingsMock({ logs });
    server.use(...mock.handlers);
    const user = await openAdminForm();

    await waitFor(() => expect(mock.auditRequests.length).toBeGreaterThan(0));
    await user.type(
      screen.getByTestId("audit-action-filter"),
      "allow_cloud_llm_for_private",
    );
    fireEvent.change(screen.getByTestId("audit-from-filter"), {
      target: { value: localDateTime("2026-10-26T02:30:00Z") },
    });
    fireEvent.change(screen.getByTestId("audit-to-filter"), {
      target: { value: localDateTime("2026-10-26T03:30:00Z") },
    });
    await user.click(screen.getByTestId("audit-filter-apply"));

    await waitFor(() => {
      const last = mock.auditRequests.at(-1);
      expect(last?.get("action")).toBe("allow_cloud_llm_for_private");
      expect(last?.get("from_time")).toBe("2026-10-26T02:30:00.000Z");
      expect(last?.get("to_time")).toBe("2026-10-26T03:30:00.000Z");
    });
    expect(await screen.findByTestId("audit-total")).toHaveTextContent("共 1 条");
    expect(screen.getByTestId("audit-result-denied")).toBeInTheDocument();
  }, 30_000);

  test("edge: audit rows are read-only — no edit/delete buttons and no selection", async () => {
    const mock = createSettingsMock({ logs: [makeAuditLog()] });
    server.use(...mock.handlers);
    await openAdminForm();

    expect(await screen.findByTestId("audit-readonly")).toHaveTextContent("不可编辑、不可删除");
    await waitFor(() => expect(screen.getAllByTestId("audit-action")).toHaveLength(1));

    expect(screen.queryByRole("button", { name: /删除|编辑/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/^删除$/)).not.toBeInTheDocument();
    expect(screen.queryByText(/^编辑$/)).not.toBeInTheDocument();

    const table = screen.getByTestId("audit-table");
    const body = table.querySelector("tbody");
    expect(body).not.toBeNull();
    expect(within(body as HTMLElement).queryByRole("checkbox")).toBeNull();
    expect(within(body as HTMLElement).queryAllByRole("button")).toHaveLength(0);

    const row = body?.querySelector("tr");
    expect(row).not.toBeNull();
    expect(row).not.toHaveAttribute("aria-selected");
    expect(row).not.toHaveAttribute("role", "button");
  }, 30_000);
});
