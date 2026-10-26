/**
 * Page: system — platform / org administrator health view (task T49).
 *
 * Shows the effective degradation level and its causes, circuit breakers,
 * provider quota, the recent degradation timeline and the model routing table.
 * Fault injection is an operator tool and is only rendered for platform_admin.
 */
import { useEffect, useState } from "react";
import type { CSSProperties, FormEvent } from "react";
import {
  Alert,
  Button,
  Card,
  Empty,
  Input,
  InputNumber,
  Radio,
  Result,
  Space,
  Spin,
  Tag,
  Typography,
} from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import dayjs from "dayjs";
import { api, auth, unwrap, type Schemas } from "@/api/client";
import { useMe } from "@/api/hooks";
import { ProblemAlert } from "@/components";
import {
  BREAKER_META,
  DATA_CLASS_LABELS,
  FAULT_COMPONENTS,
  FAULT_MODES,
  FAULT_MODE_LABELS,
  LEVEL_COLORS,
  LEVEL_LABELS,
  MAX_VISIBLE_EVENTS,
  MODEL_KIND_LABELS,
  MODEL_PROVIDER_LABELS,
  MODEL_STATUS_META,
  PROVIDER_LABELS,
  ROUTE_PURPOSE_LABELS,
  TRIGGER_LABELS,
  currentReasons,
  formatQuotaPercent,
  isLocalProvider,
  isQuotaLow,
  timelineEvents,
} from "./format";
import type { ProviderQuota, QuotaReport } from "./format";

const DEGRADE_QUERY_KEY = ["system", "degrade"] as const;
const MODELS_QUERY_KEY = ["system", "models"] as const;
const ROUTES_QUERY_KEY = ["system", "model-routes"] as const;
const QUOTA_QUERY_KEY = ["system", "quotas"] as const;

/** Grafana is an external operator tool; the dashboard uid is provisioned in deploy/observability. */
export const GRAFANA_DASHBOARD_URL = "http://localhost:3001/d/nexus-service-overview";

const tableHeadCell: CSSProperties = {
  textAlign: "left",
  padding: "8px 12px",
  borderBottom: "1px solid #f0f0f0",
  color: "#595959",
  fontWeight: 600,
};

const tableCell: CSSProperties = {
  padding: "8px 12px",
  borderBottom: "1px solid #f0f0f0",
  verticalAlign: "top",
};

function formatDateTime(value: string): string {
  return dayjs(value).format("YYYY-MM-DD HH:mm:ss");
}

/**
 * Provider quota lives on the registry service (contracts/internal.yaml).
 * Mirror its `ProviderQuota`/`QuotaReport` schema locally because the public
 * generated client deliberately only covers contracts/openapi.yaml.
 */
async function fetchQuotaReport(): Promise<QuotaReport> {
  const headers: Record<string, string> = {};
  const token = auth.get();
  if (token !== null) headers.Authorization = `Bearer ${token}`;

  const response = await fetch("/internal/registry/quota", { headers });
  if (!response.ok) {
    let problem: unknown;
    try {
      problem = await response.json();
    } catch {
      problem = undefined;
    }
    throw problem ?? new Error(`GET /internal/registry/quota → ${response.status}`);
  }
  return (await response.json()) as QuotaReport;
}

function ForbiddenPage() {
  return (
    <div data-testid="system-forbidden" style={{ maxWidth: 720, margin: "0 auto" }}>
      <Result
        status="403"
        title="403 无权限"
        subTitle="只有平台管理员（platform_admin）或机构管理员（org_admin）可以查看系统健康状态。"
      />
      <div style={{ textAlign: "center" }}>
        <Typography.Text data-testid="system-forbidden-code" code>
          FORBIDDEN
        </Typography.Text>
      </div>
    </div>
  );
}

/** Page entry point: role gate before any system request is issued. */
export function SystemPage() {
  const me = useMe();

  if (me.isPending) {
    return (
      <div data-testid="system-loading">
        <Spin /> <Typography.Text type="secondary">加载用户信息…</Typography.Text>
      </div>
    );
  }

  if (me.isError) {
    return (
      <div data-testid="page-system" style={{ maxWidth: 1200, margin: "0 auto" }}>
        <ProblemAlert error={me.error} />
      </div>
    );
  }

  const roles = me.data?.roles ?? [];
  const allowed = roles.includes("platform_admin") || roles.includes("org_admin");
  if (!allowed) return <ForbiddenPage />;

  return <AdminSystemPage isPlatformAdmin={roles.includes("platform_admin")} />;
}

function AdminSystemPage({ isPlatformAdmin }: { isPlatformAdmin: boolean }) {
  const degradeQuery = useQuery({
    queryKey: DEGRADE_QUERY_KEY,
    queryFn: async (): Promise<Schemas["DegradeState"]> => unwrap(await api.GET("/system/degrade")),
  });

  const modelsQuery = useQuery({
    queryKey: MODELS_QUERY_KEY,
    queryFn: async (): Promise<Schemas["ModelVersionPage"]> => unwrap(await api.GET("/system/models")),
  });

  const routesQuery = useQuery({
    queryKey: ROUTES_QUERY_KEY,
    queryFn: async (): Promise<Schemas["ModelRoutePage"]> =>
      unwrap(await api.GET("/system/model-routes")),
  });

  const quotaQuery = useQuery({
    queryKey: QUOTA_QUERY_KEY,
    queryFn: fetchQuotaReport,
  });

  if (degradeQuery.isError && problemCode(degradeQuery.error) === "FORBIDDEN") {
    return <ForbiddenPage />;
  }

  const degrade = degradeQuery.data;
  const models = modelsQuery.data?.items ?? [];
  const routes = routesQuery.data?.items ?? [];
  const quotas = quotaQuery.data?.providers ?? [];
  const reasons = degrade === undefined ? [] : currentReasons(degrade);

  return (
    <div data-testid="page-system" style={{ maxWidth: 1200, margin: "0 auto" }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div>
          <Typography.Title level={3} style={{ marginBottom: 4 }}>
            系统健康
          </Typography.Title>
          <Typography.Text type="secondary">
            降级等级、熔断器、provider 额度、模型路由与故障注入。所有手动变更都会写入审计日志。
          </Typography.Text>
          <div style={{ marginTop: 8 }}>
            <a
              data-testid="grafana-link"
              href={GRAFANA_DASHBOARD_URL}
              target="_blank"
              rel="noreferrer"
            >
              打开 Grafana 健康看板 ↗
            </a>
          </div>
        </div>

        {degradeQuery.isPending ? (
          <div data-testid="system-data-loading">
            <Spin /> <Typography.Text type="secondary">加载降级状态…</Typography.Text>
          </div>
        ) : null}

        {degradeQuery.isError ? <ProblemAlert error={degradeQuery.error} /> : null}

        {degrade !== undefined ? (
          <>
            <Card data-testid="system-degrade" size="small" title="当前降级等级">
              <Space direction="vertical" size="middle" style={{ width: "100%" }}>
                <Space align="center" wrap>
                  <Tag
                    data-testid="system-degrade-level"
                    color={LEVEL_COLORS[degrade.level] ?? "default"}
                    style={{ marginInlineEnd: 0, fontSize: 15 }}
                  >
                    L{degrade.level}
                  </Tag>
                  <Typography.Text strong>{LEVEL_LABELS[degrade.level] ?? "未知等级"}</Typography.Text>
                  <Typography.Text type="secondary" data-testid="system-level-breakdown">
                    全局 L{degrade.global_level} · 本机构 L{degrade.org_level}
                  </Typography.Text>
                </Space>

                {reasons.length > 0 ? (
                  <ul data-testid="system-degrade-reasons" style={{ margin: 0, paddingLeft: 20 }}>
                    {reasons.map((reason) => (
                      <li key={reason}>
                        <Typography.Text type="secondary">{reason}</Typography.Text>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <Typography.Text data-testid="system-degrade-no-reason" type="secondary">
                    {degrade.level === 0 ? "当前没有降级" : "没有记录触发原因"}
                  </Typography.Text>
                )}

                <LevelForm state={degrade} isPlatformAdmin={isPlatformAdmin} />
              </Space>
            </Card>

            <Card data-testid="system-breakers" size="small" title="熔断器状态">
              <BreakerTable breakers={degrade.breakers} />
            </Card>
          </>
        ) : null}

        <Card data-testid="system-quota" size="small" title="Provider 额度">
          {quotaQuery.isPending ? (
            <div data-testid="quota-loading">
              <Spin /> <Typography.Text type="secondary">加载额度…</Typography.Text>
            </div>
          ) : null}
          {quotaQuery.isError ? <ProblemAlert error={quotaQuery.error} /> : null}
          {quotaQuery.isSuccess ? <QuotaTable quotas={quotas} /> : null}
        </Card>

        {degrade !== undefined ? (
          <Card data-testid="system-events" size="small" title="最近降级事件">
            <DegradeTimeline events={degrade.events} />
          </Card>
        ) : null}

        <Card data-testid="system-models" size="small" title="模型版本">
          {modelsQuery.isPending ? (
            <div data-testid="models-loading">
              <Spin /> <Typography.Text type="secondary">加载模型版本…</Typography.Text>
            </div>
          ) : null}
          {modelsQuery.isError ? <ProblemAlert error={modelsQuery.error} /> : null}
          {modelsQuery.isSuccess ? <ModelTable models={models} /> : null}
        </Card>

        <Card data-testid="system-routes" size="small" title="模型路由">
          {routesQuery.isPending ? (
            <div data-testid="routes-loading">
              <Spin /> <Typography.Text type="secondary">加载模型路由…</Typography.Text>
            </div>
          ) : null}
          {routesQuery.isError ? <ProblemAlert error={routesQuery.error} /> : null}
          {routesQuery.isSuccess ? <RouteTable routes={routes} models={models} /> : null}
        </Card>

        {isPlatformAdmin ? <FaultInjectionCard /> : null}
      </Space>
    </div>
  );
}

function problemCode(error: unknown): string | null {
  if (typeof error !== "object" || error === null) return null;
  const code = (error as { code?: unknown }).code;
  return typeof code === "string" ? code : null;
}

function LevelForm({ state, isPlatformAdmin }: { state: Schemas["DegradeState"]; isPlatformAdmin: boolean }) {
  const queryClient = useQueryClient();
  const [level, setLevel] = useState(String(state.level));
  const [scope, setScope] = useState<"org" | "global">("org");
  const [reason, setReason] = useState("");
  const [reasonError, setReasonError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    setLevel(String(state.level));
  }, [state.level]);

  const save = useMutation({
    mutationFn: async (body: Schemas["DegradeStateUpdate"]): Promise<Schemas["DegradeState"]> =>
      unwrap(await api.PUT("/system/degrade", { body })),
    onSuccess: async (updated) => {
      queryClient.setQueryData(DEGRADE_QUERY_KEY, updated);
      setReason("");
      setSaved(true);
      await queryClient.invalidateQueries({ queryKey: DEGRADE_QUERY_KEY });
    },
  });

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmed = reason.trim();
    if (trimmed === "") {
      setReasonError("请填写变更理由（会写入审计日志）");
      return;
    }
    setReasonError(null);
    setSaved(false);
    save.mutate({ level: Number(level), reason: trimmed, scope });
  };

  return (
    <form data-testid="degrade-form" onSubmit={submit}>
      <Space direction="vertical" size="small" style={{ width: "100%" }}>
        <Typography.Text strong>手动设置降级等级（L0–L4）</Typography.Text>
        <Space wrap size="middle" align="end">
          <label style={{ display: "block" }}>
            <Typography.Text>等级</Typography.Text>
            <select
              data-testid="degrade-level-select"
              aria-label="降级等级"
              value={level}
              onChange={(event) => {
                setLevel(event.target.value);
                setSaved(false);
              }}
              style={{ display: "block", width: 140, marginTop: 4, padding: "4px 8px" }}
            >
              {[0, 1, 2, 3, 4].map((value) => (
                <option key={value} value={String(value)}>
                  L{value} · {LEVEL_LABELS[value]}
                </option>
              ))}
            </select>
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>范围</Typography.Text>
            {isPlatformAdmin ? (
              <Radio.Group
                data-testid="degrade-scope"
                value={scope}
                onChange={(event) => setScope(event.target.value as "org" | "global")}
                style={{ display: "block", marginTop: 4 }}
              >
                <Radio.Button value="org">本机构（org）</Radio.Button>
                <Radio.Button value="global">全局（global）</Radio.Button>
              </Radio.Group>
            ) : (
              <div data-testid="degrade-scope-fixed" style={{ marginTop: 8 }}>
                本机构（scope=org）
              </div>
            )}
          </label>
        </Space>

        <Input.TextArea
          data-testid="degrade-reason"
          aria-label="降级变更理由"
          value={reason}
          onChange={(event) => {
            setReason(event.target.value);
            setReasonError(null);
            setSaved(false);
          }}
          rows={2}
          maxLength={1000}
          placeholder="说明为什么手动调整降级等级（必填，写入审计日志）"
        />
        {reasonError !== null ? (
          <Alert data-testid="degrade-reason-error" type="error" showIcon message={reasonError} />
        ) : null}
        {save.isError ? <ProblemAlert error={save.error} /> : null}
        {saved ? (
          <Alert data-testid="degrade-save-success" type="success" showIcon message="降级等级已更新" />
        ) : null}

        <Button type="primary" htmlType="submit" data-testid="degrade-submit" loading={save.isPending}>
          保存降级等级
        </Button>
      </Space>
    </form>
  );
}

function BreakerTable({ breakers }: { breakers: Schemas["DegradeState"]["breakers"] }) {
  const entries = Object.entries(breakers).sort(([left], [right]) => left.localeCompare(right));
  if (entries.length === 0) {
    return (
      <div data-testid="breakers-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有启用的熔断器" />
      </div>
    );
  }

  return (
    <table data-testid="breaker-table" style={{ width: "100%", borderCollapse: "collapse" }}>
      <thead>
        <tr>
          <th style={tableHeadCell}>组件</th>
          <th style={tableHeadCell}>状态</th>
        </tr>
      </thead>
      <tbody>
        {entries.map(([name, status]) => {
          const meta = BREAKER_META[status];
          return (
            <tr key={name} data-testid={`breaker-row-${name}`}>
              <td style={tableCell}>
                <Typography.Text code>{name}</Typography.Text>
              </td>
              <td style={tableCell}>
                <Tag data-testid={`breaker-status-${name}`} color={meta?.color ?? "default"}>
                  {meta?.label ?? status}
                </Tag>
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function QuotaTable({ quotas }: { quotas: ProviderQuota[] }) {
  if (quotas.length === 0) {
    return (
      <div data-testid="quota-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无 provider 额度数据" />
      </div>
    );
  }

  return (
    <table data-testid="quota-table" style={{ width: "100%", borderCollapse: "collapse" }}>
      <thead>
        <tr>
          <th style={tableHeadCell}>Provider</th>
          <th style={tableHeadCell}>剩余 / 总量</th>
          <th style={tableHeadCell}>剩余比例</th>
          <th style={tableHeadCell}>状态</th>
          <th style={tableHeadCell}>重置时间</th>
        </tr>
      </thead>
      <tbody>
        {quotas.map((quota) => {
          const low = isQuotaLow(quota.remaining, quota.quota);
          return (
            <tr
              key={quota.provider}
              data-testid={`quota-row-${quota.provider}`}
              style={low ? { backgroundColor: "#fff1f0" } : undefined}
            >
              <td style={tableCell}>{PROVIDER_LABELS[quota.provider] ?? quota.provider}</td>
              <td style={tableCell} data-testid={`quota-amount-${quota.provider}`}>
                {quota.remaining} / {quota.quota}
              </td>
              <td style={tableCell} data-testid={`quota-percent-${quota.provider}`}>
                {formatQuotaPercent(quota.remaining, quota.quota)}
              </td>
              <td style={tableCell}>
                {low ? (
                  <Tag data-testid={`quota-warning-${quota.provider}`} color="red">
                    额度不足
                  </Tag>
                ) : (
                  <Tag color="green">正常</Tag>
                )}
              </td>
              <td style={tableCell}>{formatDateTime(quota.reset_at)}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function DegradeTimeline({ events }: { events: Schemas["DegradeEvent"][] }) {
  const { visible, truncated } = timelineEvents(events);
  if (visible.length === 0) {
    return (
      <div data-testid="degrade-events-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无降级事件" />
      </div>
    );
  }

  return (
    <Space direction="vertical" size="small" style={{ width: "100%" }}>
      <ol data-testid="degrade-events" style={{ margin: 0, paddingLeft: 20 }}>
        {visible.map((event, index) => (
          <li data-testid="degrade-event" key={`${event.at}-${event.component}-${index}`}>
            <Space wrap size="small">
              <Typography.Text type="secondary">{formatDateTime(event.at)}</Typography.Text>
              <Tag color={LEVEL_COLORS[event.level] ?? "default"}>L{event.level}</Tag>
              <Typography.Text code>{event.component}</Typography.Text>
              <Typography.Text>{event.reason}</Typography.Text>
              <Tag>{TRIGGER_LABELS[event.trigger] ?? event.trigger}</Tag>
            </Space>
          </li>
        ))}
      </ol>
      {truncated ? (
        <Alert
          data-testid="degrade-events-truncated"
          type="info"
          showIcon
          message={`仅显示最近 ${MAX_VISIBLE_EVENTS} 条降级事件（共 ${events.length} 条）`}
        />
      ) : null}
    </Space>
  );
}

function ModelTable({ models }: { models: Schemas["ModelVersion"][] }) {
  if (models.length === 0) {
    return (
      <div data-testid="models-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无模型版本" />
      </div>
    );
  }

  return (
    <table data-testid="model-table" style={{ width: "100%", borderCollapse: "collapse" }}>
      <thead>
        <tr>
          <th style={tableHeadCell}>Code</th>
          <th style={tableHeadCell}>类型</th>
          <th style={tableHeadCell}>Provider</th>
          <th style={tableHeadCell}>模型</th>
          <th style={tableHeadCell}>上下文</th>
          <th style={tableHeadCell}>状态</th>
        </tr>
      </thead>
      <tbody>
        {models.map((model) => {
          const status = MODEL_STATUS_META[model.status];
          return (
            <tr key={model.id} data-testid={`model-row-${model.id}`}>
              <td style={tableCell}>
                <Typography.Text code>{model.code}</Typography.Text>
              </td>
              <td style={tableCell}>{MODEL_KIND_LABELS[model.kind] ?? model.kind}</td>
              <td style={tableCell}>{MODEL_PROVIDER_LABELS[model.provider] ?? model.provider}</td>
              <td style={tableCell}>{model.model_name}</td>
              <td style={tableCell}>{model.context_budget_tokens.toLocaleString()}</td>
              <td style={tableCell}>
                <Tag color={status?.color ?? "default"}>{status?.label ?? model.status}</Tag>
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function RouteTable({
  routes,
  models,
}: {
  routes: Schemas["ModelRoute"][];
  models: Schemas["ModelVersion"][];
}) {
  if (routes.length === 0) {
    return (
      <div data-testid="routes-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无模型路由" />
      </div>
    );
  }

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Alert
        type="info"
        showIcon
        message="私有资料只能用本地模型"
        description="private 路由的云端模型选项已被禁用；选择只会在 vLLM / model_server 之间进行。"
      />
      {routes.map((route) => (
        <RouteEditor
          key={`${route.purpose}-${route.data_class}`}
          route={route}
          models={models}
        />
      ))}
    </Space>
  );
}

function RouteEditor({ route, models }: { route: Schemas["ModelRoute"]; models: Schemas["ModelVersion"][] }) {
  const queryClient = useQueryClient();
  const privateRoute = route.data_class === "private";
  const [primaryId, setPrimaryId] = useState(route.primary.id);
  const [fallbackId, setFallbackId] = useState(route.fallback?.id ?? "");
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    setPrimaryId(route.primary.id);
    setFallbackId(route.fallback?.id ?? "");
  }, [route.primary.id, route.fallback?.id]);

  const save = useMutation({
    mutationFn: async (body: Schemas["ModelRouteUpdate"]): Promise<Schemas["ModelRoute"]> =>
      unwrap(await api.PUT("/system/model-routes", { body })),
    onSuccess: (updated) => {
      queryClient.setQueryData<Schemas["ModelRoutePage"]>(ROUTES_QUERY_KEY, (current) => {
        if (current === undefined) return current;
        return {
          ...current,
          items: current.items.map((item) =>
            item.purpose === updated.purpose && item.data_class === updated.data_class ? updated : item,
          ),
        };
      });
      setSaved(true);
    },
  });

  const currentFallback = route.fallback?.id ?? null;
  const dirty = primaryId !== route.primary.id || (fallbackId === "" ? null : fallbackId) !== currentFallback;
  const cloudPrimary = privateRoute && !isLocalProvider(route.primary.provider);

  const submit = () => {
    setSaved(false);
    const body: Schemas["ModelRouteUpdate"] = {
      purpose: route.purpose,
      data_class: route.data_class,
      primary_model_id: primaryId,
      fallback_model_id: fallbackId === "" ? null : fallbackId,
    };
    save.mutate(body);
  };

  const optionId = (modelId: string) => `route-${route.purpose}-${route.data_class}-option-${modelId}`;

  return (
    <div
      data-testid={`route-row-${route.purpose}-${route.data_class}`}
      style={{ border: "1px solid #f0f0f0", borderRadius: 6, padding: 12 }}
    >
      <Space direction="vertical" size="small" style={{ width: "100%" }}>
        <Space wrap size="small">
          <Typography.Text strong>{ROUTE_PURPOSE_LABELS[route.purpose] ?? route.purpose}</Typography.Text>
          <Tag color={privateRoute ? "red" : "blue"}>
            {DATA_CLASS_LABELS[route.data_class] ?? route.data_class}
          </Tag>
          {cloudPrimary ? (
            <Tag data-testid={`route-cloud-warning-${route.purpose}-${route.data_class}`} color="red">
              当前 primary 是云端模型，违反私有资料策略
            </Tag>
          ) : null}
        </Space>

        <Space wrap size="middle" align="end">
          <label style={{ display: "block" }}>
            <Typography.Text>primary</Typography.Text>
            <select
              data-testid={`route-primary-${route.purpose}-${route.data_class}`}
              aria-label={`${ROUTE_PURPOSE_LABELS[route.purpose]} primary`}
              value={primaryId}
              onChange={(event) => {
                setPrimaryId(event.target.value);
                setSaved(false);
              }}
              style={{ display: "block", minWidth: 280, marginTop: 4, padding: "4px 8px" }}
            >
              {models.map((model) => {
                const blocked = privateRoute && !isLocalProvider(model.provider);
                return (
                  <option
                    key={model.id}
                    value={model.id}
                    data-testid={optionId(model.id)}
                    disabled={blocked}
                    title={blocked ? "私有资料只能用本地模型" : undefined}
                  >
                    {model.code} · {MODEL_PROVIDER_LABELS[model.provider] ?? model.provider}
                  </option>
                );
              })}
            </select>
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>fallback</Typography.Text>
            <select
              data-testid={`route-fallback-${route.purpose}-${route.data_class}`}
              aria-label={`${ROUTE_PURPOSE_LABELS[route.purpose]} fallback`}
              value={fallbackId}
              onChange={(event) => {
                setFallbackId(event.target.value);
                setSaved(false);
              }}
              style={{ display: "block", minWidth: 280, marginTop: 4, padding: "4px 8px" }}
            >
              <option value="">无</option>
              {models.map((model) => {
                const blocked = privateRoute && !isLocalProvider(model.provider);
                return (
                  <option
                    key={model.id}
                    value={model.id}
                    data-testid={`${optionId(model.id)}-fallback`}
                    disabled={blocked}
                    title={blocked ? "私有资料只能用本地模型" : undefined}
                  >
                    {model.code} · {MODEL_PROVIDER_LABELS[model.provider] ?? model.provider}
                  </option>
                );
              })}
            </select>
          </label>

          <Button
            data-testid={`route-save-${route.purpose}-${route.data_class}`}
            loading={save.isPending}
            disabled={!dirty}
            onClick={submit}
          >
            保存路由
          </Button>
        </Space>

        {privateRoute ? (
          <Typography.Text
            data-testid={`route-private-note-${route.purpose}`}
            type="secondary"
          >
            私有资料只能用本地模型（云端模型已禁用）
          </Typography.Text>
        ) : null}
        {save.isError ? <ProblemAlert error={save.error} /> : null}
        {saved ? (
          <Alert
            data-testid={`route-save-success-${route.purpose}-${route.data_class}`}
            type="success"
            showIcon
            message="路由已更新"
          />
        ) : null}
      </Space>
    </div>
  );
}

function FaultInjectionCard() {
  const [component, setComponent] = useState<(typeof FAULT_COMPONENTS)[number]>("deepseek");
  const [mode, setMode] = useState<(typeof FAULT_MODES)[number]>("off");
  const [duration, setDuration] = useState(60);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [created, setCreated] = useState<Schemas["FaultInjection"] | null>(null);

  const create = useMutation({
    mutationFn: async (body: Schemas["FaultInjectionCreate"]): Promise<Schemas["FaultInjection"]> =>
      unwrap(await api.POST("/system/fault-injections", { body })),
    onSuccess: (injection) => setCreated(injection),
  });

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!Number.isInteger(duration) || duration < 1 || duration > 3600) {
      setValidationError("持续时间必须是 1–3600 之间的整数秒");
      return;
    }
    setValidationError(null);
    setCreated(null);
    create.mutate({ component, mode, duration_s: duration });
  };

  return (
    <Card data-testid="fault-form-card" size="small" title="故障注入（仅 platform_admin）">
      <form data-testid="fault-form" onSubmit={submit}>
        <Space direction="vertical" size="small" style={{ width: "100%" }}>
          <Alert
            type="warning"
            showIcon
            message="故障注入会临时改变线上组件行为"
            description="仅用于演练与评测（E7）。到期后自动恢复；操作会写入审计日志。"
          />

          <Space wrap size="middle" align="end">
            <label style={{ display: "block" }}>
              <Typography.Text>组件</Typography.Text>
              <select
                data-testid="fault-component"
                aria-label="故障注入组件"
                value={component}
                onChange={(event) =>
                  setComponent(event.target.value as (typeof FAULT_COMPONENTS)[number])
                }
                style={{ display: "block", width: 180, marginTop: 4, padding: "4px 8px" }}
              >
                {FAULT_COMPONENTS.map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </select>
            </label>

            <label style={{ display: "block" }}>
              <Typography.Text>模式</Typography.Text>
              <select
                data-testid="fault-mode"
                aria-label="故障注入模式"
                value={mode}
                onChange={(event) => setMode(event.target.value as (typeof FAULT_MODES)[number])}
                style={{ display: "block", width: 200, marginTop: 4, padding: "4px 8px" }}
              >
                {FAULT_MODES.map((item) => (
                  <option key={item} value={item}>
                    {FAULT_MODE_LABELS[item]}
                  </option>
                ))}
              </select>
            </label>

            <label style={{ display: "block" }}>
              <Typography.Text>时长（秒）</Typography.Text>
              <div style={{ marginTop: 4 }}>
                <InputNumber
                  data-testid="fault-duration"
                  aria-label="故障注入时长（秒）"
                  min={1}
                  max={3600}
                  value={duration}
                  onChange={(value) => setDuration(typeof value === "number" ? value : 1)}
                  style={{ width: 160 }}
                />
              </div>
            </label>
          </Space>

          {validationError !== null ? (
            <Alert data-testid="fault-validation-error" type="error" showIcon message={validationError} />
          ) : null}
          {create.isError ? <ProblemAlert error={create.error} /> : null}
          {created !== null ? (
            <Alert
              data-testid="fault-success"
              type="success"
              showIcon
              message="故障注入已创建"
              description={`${created.component} · ${created.mode} · 有效至 ${formatDateTime(created.active_until)}`}
            />
          ) : null}

          <Button type="primary" htmlType="submit" data-testid="fault-submit" loading={create.isPending}>
            创建故障注入
          </Button>
        </Space>
      </form>
    </Card>
  );
}

export default SystemPage;
