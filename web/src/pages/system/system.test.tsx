import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { theme } from "antd";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { auth, type Schemas } from "@/api/client";
import { server } from "@/test/msw/server";
import { GRAFANA_DASHBOARD_URL, SystemPage } from "./index";
import {
  CLOUD_MODEL_ID,
  LOCAL_MODEL_ID,
  createSystemMock,
  makeDegradeEvent,
  makeProviderQuota,
  meHandler,
} from "./system.msw";

function renderSystem(
  roles: Schemas["Role"][],
  mock: ReturnType<typeof createSystemMock> = createSystemMock(),
) {
  auth.set("test-token");
  server.use(meHandler(roles), ...mock.handlers);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return {
    mock,
    ...render(
      <QueryClientProvider client={client}>
        <SystemPage />
      </QueryClientProvider>,
    ),
  };
}

async function waitForSystemPage() {
  expect(await screen.findByTestId("page-system")).toBeInTheDocument();
  expect(await screen.findByTestId("system-degrade-level")).toBeInTheDocument();
}

describe("permissions", () => {
  test("AC1/edge: analysts see 403 FORBIDDEN and no health data", async () => {
    renderSystem(["analyst", "reviewer"]);

    expect(await screen.findByTestId("system-forbidden")).toBeInTheDocument();
    expect(screen.getByTestId("system-forbidden-code")).toHaveTextContent("FORBIDDEN");
    expect(screen.queryByTestId("page-system")).not.toBeInTheDocument();
    expect(screen.queryByTestId("system-degrade-level")).not.toBeInTheDocument();
  });

  test("edge: org_admin cannot see the fault-injection form", async () => {
    renderSystem(["org_admin"]);
    await waitForSystemPage();

    expect(screen.queryByTestId("fault-form-card")).not.toBeInTheDocument();
    expect(screen.queryByTestId("fault-form")).not.toBeInTheDocument();
  });

  test("platform_admin sees and can submit the fault-injection form", async () => {
    const { mock } = renderSystem(["platform_admin"]);
    await waitForSystemPage();

    expect(await screen.findByTestId("fault-form")).toBeInTheDocument();
    fireEvent.change(screen.getByTestId("fault-component"), { target: { value: "qcc_mcp" } });
    fireEvent.change(screen.getByTestId("fault-mode"), { target: { value: "circuit_open" } });
    fireEvent.click(screen.getByTestId("fault-submit"));

    await waitFor(() => expect(mock.faultBodies).toHaveLength(1));
    expect(mock.faultBodies[0]).toEqual({
      component: "qcc_mcp",
      mode: "circuit_open",
      duration_s: 60,
    });
    expect(await screen.findByTestId("fault-success")).toHaveTextContent("故障注入已创建");
  });
});

describe("degradation", () => {
  test("AC1: level 2 shows the level and reason at the top and in the event timeline", async () => {
    renderSystem(["org_admin"]);
    await waitForSystemPage();

    expect(screen.getByTestId("system-degrade-level")).toHaveTextContent("L2");
    expect(screen.getByTestId("system-level-breakdown")).toHaveTextContent("全局 L2");
    expect(screen.getByTestId("system-degrade-reasons")).toHaveTextContent("企查查熔断");

    const events = screen.getAllByTestId("degrade-event");
    expect(events).toHaveLength(1);
    expect(events[0]).toHaveTextContent("qcc_mcp");
    expect(events[0]).toHaveTextContent("企查查熔断");
    expect(events[0]).toHaveTextContent("自动触发");
  });

  test("AC2: org_admin sets level 3 with a reason, sends scope=org and refreshes", async () => {
    const { mock } = renderSystem(["org_admin"]);
    await waitForSystemPage();

    // A manual change without a reason is blocked before the request.
    fireEvent.click(screen.getByTestId("degrade-submit"));
    expect(await screen.findByTestId("degrade-reason-error")).toHaveTextContent("请填写变更理由");
    expect(mock.putBodies).toHaveLength(0);

    fireEvent.change(screen.getByTestId("degrade-level-select"), { target: { value: "3" } });
    fireEvent.change(screen.getByTestId("degrade-reason"), {
      target: { value: "企查查持续熔断，手动降级" },
    });
    fireEvent.click(screen.getByTestId("degrade-submit"));

    await waitFor(() => expect(mock.putBodies).toHaveLength(1));
    expect(mock.putBodies[0]).toEqual({
      level: 3,
      reason: "企查查持续熔断，手动降级",
      scope: "org",
    });

    // The page invalidates GET /system/degrade after the successful PUT.
    await waitFor(() => expect(mock.degradeGets).toBeGreaterThanOrEqual(2));
    await waitFor(() =>
      expect(screen.getByTestId("system-degrade-level")).toHaveTextContent("L3"),
    );
    expect(screen.getByTestId("degrade-save-success")).toHaveTextContent("降级等级已更新");
  });

  test("edge: an empty breaker map shows 没有启用的熔断器", async () => {
    renderSystem(["org_admin"], createSystemMock({ degrade: { breakers: {} } }));
    await waitForSystemPage();

    expect(await screen.findByTestId("breakers-empty")).toHaveTextContent("没有启用的熔断器");
    expect(screen.queryByTestId("breaker-table")).not.toBeInTheDocument();
  });

  test("breakers render closed/open/half_open with distinct status colours", async () => {
    renderSystem([
      "org_admin",
    ], createSystemMock({ degrade: { breakers: { a: "closed", b: "open", c: "half_open" } } }));
    await waitForSystemPage();

    expect(await screen.findByTestId("breaker-status-a")).toHaveTextContent("closed");
    expect(screen.getByTestId("breaker-status-b")).toHaveTextContent("open");
    expect(screen.getByTestId("breaker-status-c")).toHaveTextContent("half_open");
  });

  test("edge: more than 50 events shows only the newest 50 with a hint", async () => {
    const events = Array.from({ length: 51 }, (_value, index) =>
      makeDegradeEvent({
        reason: `event-${index}`,
        at: new Date(Date.UTC(2026, 9, 26, 0, 0, index)).toISOString(),
      }),
    );
    renderSystem(["org_admin"], createSystemMock({ degrade: { events } }));
    await waitForSystemPage();

    await waitFor(() => expect(screen.getAllByTestId("degrade-event")).toHaveLength(50));
    expect(screen.queryByText("event-0")).not.toBeInTheDocument();
    expect(screen.getByText("event-50")).toBeInTheDocument();
    expect(screen.getByTestId("degrade-events-truncated")).toHaveTextContent(
      "仅显示最近 50 条降级事件（共 51 条）",
    );
  });
});

describe("provider quota", () => {
  test("AC3: a row at 10% is red and marked 额度不足", async () => {
    renderSystem(
      ["org_admin"],
      createSystemMock({
        quotas: [
          makeProviderQuota({ provider: "qcc_mcp", remaining: 10, quota: 100, degraded: true }),
          makeProviderQuota({
            provider: "akshare",
            remaining: 900,
            quota: 1000,
            degraded: false,
          }),
        ],
      }),
    );

    const lowRow = await screen.findByTestId("quota-row-qcc_mcp");
    // The highlight is a theme token (dark mode uses the same token), not a hardcoded pink.
    const { colorErrorBg } = theme.getDesignToken();
    expect(lowRow).toHaveStyle({ backgroundColor: colorErrorBg });
    expect(within(lowRow).getByTestId("quota-warning-qcc_mcp")).toHaveTextContent("额度不足");
    expect(within(lowRow).getByTestId("quota-percent-qcc_mcp")).toHaveTextContent("10%");
    expect(within(lowRow).getByTestId("quota-amount-qcc_mcp")).toHaveTextContent("10 / 100");

    const healthyRow = screen.getByTestId("quota-row-akshare");
    expect(healthyRow).not.toHaveStyle({ backgroundColor: colorErrorBg });
    expect(within(healthyRow).queryByText("额度不足")).not.toBeInTheDocument();
    expect(within(healthyRow).getByTestId("quota-percent-akshare")).toHaveTextContent("90%");
  });
});

describe("model routing", () => {
  test("AC4: private routes disable cloud models and explain why", async () => {
    renderSystem(
      ["org_admin"],
      createSystemMock({
        routes: [
          {
            purpose: "extract",
            data_class: "private",
            primary: {
              id: LOCAL_MODEL_ID,
              code: "qwen2.5-14b-lora-v3",
              kind: "lora_adapter",
              provider: "vllm",
              model_name: "qwen2.5-14b-instruct",
              base_model_code: "qwen2.5-14b-instruct",
              adapter_object_key: null,
              quantization: "awq",
              context_budget_tokens: 32768,
              status: "available",
              metrics: {},
              created_at: "2026-10-20T08:00:00Z",
            },
            fallback: null,
            updated_at: "2026-10-25T08:00:00Z",
          },
          {
            purpose: "qa",
            data_class: "public",
            primary: {
              id: CLOUD_MODEL_ID,
              code: "deepseek-chat",
              kind: "base_chat",
              provider: "deepseek",
              model_name: "deepseek-chat",
              base_model_code: null,
              adapter_object_key: null,
              quantization: null,
              context_budget_tokens: 64000,
              status: "available",
              metrics: {},
              created_at: "2026-10-20T08:00:00Z",
            },
            fallback: null,
            updated_at: "2026-10-25T08:00:00Z",
          },
        ],
      }),
    );
    await waitForSystemPage();

    const privateSelect = await screen.findByTestId("route-primary-extract-private");
    const blocked = within(privateSelect).getByTestId(
      `route-extract-private-option-${CLOUD_MODEL_ID}`,
    );
    expect(blocked).toBeDisabled();
    expect(blocked).toHaveAttribute("title", "私有资料只能用本地模型");
    expect(within(privateSelect).getByTestId(`route-extract-private-option-${LOCAL_MODEL_ID}`))
      .not.toBeDisabled();
    expect(screen.getByTestId("route-private-note-extract")).toHaveTextContent(
      "私有资料只能用本地模型",
    );

    // Public routes may still use the cloud model.
    const publicSelect = screen.getByTestId("route-primary-qa-public");
    expect(
      within(publicSelect).getByTestId(`route-qa-public-option-${CLOUD_MODEL_ID}`),
    ).not.toBeDisabled();
  });
});

describe("page shell", () => {
  test("links to the provisioned Grafana health dashboard", async () => {
    renderSystem(["org_admin"]);
    await waitForSystemPage();

    const link = screen.getByTestId("grafana-link");
    expect(link).toHaveAttribute("href", GRAFANA_DASHBOARD_URL);
    expect(link).toHaveAttribute("target", "_blank");
  });
});
