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
  theme,
} from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import dayjs from "dayjs";
import { api, auth, unwrap, type Schemas } from "@/api/client";
import { useMe } from "@/api/hooks";
import { ProblemAlert } from "@/components";
import { useI18n } from "@/i18n";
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

// A neutral translucent separator works on both the light and the dark surface.
const TABLE_BORDER = "1px solid rgba(128, 128, 128, 0.3)";

const tableHeadCell: CSSProperties = {
  textAlign: "left",
  padding: "8px 12px",
  borderBottom: TABLE_BORDER,
  color: "inherit",
  fontWeight: 600,
};

const tableCell: CSSProperties = {
  padding: "8px 12px",
  borderBottom: TABLE_BORDER,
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
  const { t } = useI18n();
  return (
    <div data-testid="system-forbidden" style={{ maxWidth: 720, margin: "0 auto" }}>
      <Result
        status="403"
        title={t("system.forbidden_title")}
        subTitle={t("system.forbidden_subtitle")}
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
  const { t } = useI18n();
  const me = useMe();

  if (me.isPending) {
    return (
      <div data-testid="system-loading">
        <Spin /> <Typography.Text type="secondary">{t("system.loading_user")}</Typography.Text>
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
  const { t } = useI18n();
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
            {t("system.title")}
          </Typography.Title>
          <Typography.Text type="secondary">{t("system.subtitle")}</Typography.Text>
          <div style={{ marginTop: 8 }}>
            <a
              data-testid="grafana-link"
              href={GRAFANA_DASHBOARD_URL}
              target="_blank"
              rel="noreferrer"
            >
              {t("system.grafana_link")}
            </a>
          </div>
        </div>

        {degradeQuery.isPending ? (
          <div data-testid="system-data-loading">
            <Spin /> <Typography.Text type="secondary">{t("system.loading_degrade")}</Typography.Text>
          </div>
        ) : null}

        {degradeQuery.isError ? <ProblemAlert error={degradeQuery.error} /> : null}

        {degrade !== undefined ? (
          <>
            <Card data-testid="system-degrade" size="small" title={t("system.degrade_card")}>
              <Space direction="vertical" size="middle" style={{ width: "100%" }}>
                <Space align="center" wrap>
                  <Tag
                    data-testid="system-degrade-level"
                    color={LEVEL_COLORS[degrade.level] ?? "default"}
                    style={{ marginInlineEnd: 0, fontSize: 15 }}
                  >
                    L{degrade.level}
                  </Tag>
                  <Typography.Text strong>
                    {t(LEVEL_LABELS[degrade.level] ?? "system.level_unknown")}
                  </Typography.Text>
                  <Typography.Text type="secondary" data-testid="system-level-breakdown">
                    {t("system.level_breakdown", {
                      global: degrade.global_level,
                      org: degrade.org_level,
                    })}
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
                    {degrade.level === 0 ? t("system.no_degrade") : t("system.no_reasons")}
                  </Typography.Text>
                )}

                <LevelForm state={degrade} isPlatformAdmin={isPlatformAdmin} />
              </Space>
            </Card>

            <Card data-testid="system-breakers" size="small" title={t("system.breakers_card")}>
              <BreakerTable breakers={degrade.breakers} />
            </Card>
          </>
        ) : null}

        <Card data-testid="system-quota" size="small" title={t("system.quota_card")}>
          {quotaQuery.isPending ? (
            <div data-testid="quota-loading">
              <Spin /> <Typography.Text type="secondary">{t("system.loading_quota")}</Typography.Text>
            </div>
          ) : null}
          {quotaQuery.isError ? <ProblemAlert error={quotaQuery.error} /> : null}
          {quotaQuery.isSuccess ? <QuotaTable quotas={quotas} /> : null}
        </Card>

        {degrade !== undefined ? (
          <Card data-testid="system-events" size="small" title={t("system.events_card")}>
            <DegradeTimeline events={degrade.events} />
          </Card>
        ) : null}

        <Card data-testid="system-models" size="small" title={t("system.models_card")}>
          {modelsQuery.isPending ? (
            <div data-testid="models-loading">
              <Spin /> <Typography.Text type="secondary">{t("system.loading_models")}</Typography.Text>
            </div>
          ) : null}
          {modelsQuery.isError ? <ProblemAlert error={modelsQuery.error} /> : null}
          {modelsQuery.isSuccess ? <ModelTable models={models} /> : null}
        </Card>

        <Card data-testid="system-routes" size="small" title={t("system.routes_card")}>
          {routesQuery.isPending ? (
            <div data-testid="routes-loading">
              <Spin /> <Typography.Text type="secondary">{t("system.loading_routes")}</Typography.Text>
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
  const { t } = useI18n();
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
      setReasonError(t("system.reason_required"));
      return;
    }
    setReasonError(null);
    setSaved(false);
    save.mutate({ level: Number(level), reason: trimmed, scope });
  };

  return (
    <form data-testid="degrade-form" onSubmit={submit}>
      <Space direction="vertical" size="small" style={{ width: "100%" }}>
        <Typography.Text strong>{t("system.degrade_form_title")}</Typography.Text>
        <Space wrap size="middle" align="end">
          <label style={{ display: "block" }}>
            <Typography.Text>{t("system.level_label")}</Typography.Text>
            <select
              data-testid="degrade-level-select"
              aria-label={t("system.level_aria")}
              value={level}
              onChange={(event) => {
                setLevel(event.target.value);
                setSaved(false);
              }}
              style={{ display: "block", width: 140, marginTop: 4, padding: "4px 8px" }}
            >
              {[0, 1, 2, 3, 4].map((value) => (
                <option key={value} value={String(value)}>
                  {t("system.level_option", { level: value, label: t(LEVEL_LABELS[value]) })}
                </option>
              ))}
            </select>
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>{t("system.scope_label")}</Typography.Text>
            {isPlatformAdmin ? (
              <Radio.Group
                data-testid="degrade-scope"
                value={scope}
                onChange={(event) => setScope(event.target.value as "org" | "global")}
                style={{ display: "block", marginTop: 4 }}
              >
                <Radio.Button value="org">{t("system.scope_org")}</Radio.Button>
                <Radio.Button value="global">{t("system.scope_global")}</Radio.Button>
              </Radio.Group>
            ) : (
              <div data-testid="degrade-scope-fixed" style={{ marginTop: 8 }}>
                {t("system.scope_org_fixed")}
              </div>
            )}
          </label>
        </Space>

        <Input.TextArea
          data-testid="degrade-reason"
          aria-label={t("system.reason_aria")}
          value={reason}
          onChange={(event) => {
            setReason(event.target.value);
            setReasonError(null);
            setSaved(false);
          }}
          rows={2}
          maxLength={1000}
          placeholder={t("system.reason_placeholder")}
        />
        {reasonError !== null ? (
          <Alert data-testid="degrade-reason-error" type="error" showIcon message={reasonError} />
        ) : null}
        {save.isError ? <ProblemAlert error={save.error} /> : null}
        {saved ? (
          <Alert
            data-testid="degrade-save-success"
            type="success"
            showIcon
            message={t("system.degrade_saved")}
          />
        ) : null}

        <Button type="primary" htmlType="submit" data-testid="degrade-submit" loading={save.isPending}>
          {t("system.degrade_save")}
        </Button>
      </Space>
    </form>
  );
}

function BreakerTable({ breakers }: { breakers: Schemas["DegradeState"]["breakers"] }) {
  const { t } = useI18n();
  const entries = Object.entries(breakers).sort(([left], [right]) => left.localeCompare(right));
  if (entries.length === 0) {
    return (
      <div data-testid="breakers-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t("system.breakers_empty")} />
      </div>
    );
  }

  return (
    <table data-testid="breaker-table" style={{ width: "100%", borderCollapse: "collapse" }}>
      <thead>
        <tr>
          <th style={tableHeadCell}>{t("system.col_component")}</th>
          <th style={tableHeadCell}>{t("system.col_status")}</th>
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
                  {meta ? t(meta.label) : status}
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
  const { token } = theme.useToken();
  const { t } = useI18n();
  if (quotas.length === 0) {
    return (
      <div data-testid="quota-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t("system.quota_empty")} />
      </div>
    );
  }

  return (
    <table data-testid="quota-table" style={{ width: "100%", borderCollapse: "collapse" }}>
      <thead>
        <tr>
          <th style={tableHeadCell}>{t("system.col_provider")}</th>
          <th style={tableHeadCell}>{t("system.col_quota_amount")}</th>
          <th style={tableHeadCell}>{t("system.col_quota_percent")}</th>
          <th style={tableHeadCell}>{t("system.col_status")}</th>
          <th style={tableHeadCell}>{t("system.col_reset_at")}</th>
        </tr>
      </thead>
      <tbody>
        {quotas.map((quota) => {
          const low = isQuotaLow(quota.remaining, quota.quota);
          return (
            <tr
              key={quota.provider}
              data-testid={`quota-row-${quota.provider}`}
              style={low ? { backgroundColor: token.colorErrorBg } : undefined}
            >
              <td style={tableCell}>{t(PROVIDER_LABELS[quota.provider] ?? quota.provider)}</td>
              <td style={tableCell} data-testid={`quota-amount-${quota.provider}`}>
                {quota.remaining} / {quota.quota}
              </td>
              <td style={tableCell} data-testid={`quota-percent-${quota.provider}`}>
                {formatQuotaPercent(quota.remaining, quota.quota)}
              </td>
              <td style={tableCell}>
                {low ? (
                  <Tag data-testid={`quota-warning-${quota.provider}`} color="red">
                    {t("system.quota_low")}
                  </Tag>
                ) : (
                  <Tag color="green">{t("system.quota_ok")}</Tag>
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
  const { t } = useI18n();
  const { visible, truncated } = timelineEvents(events);
  if (visible.length === 0) {
    return (
      <div data-testid="degrade-events-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t("system.events_empty")} />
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
              <Tag>{t(TRIGGER_LABELS[event.trigger] ?? event.trigger)}</Tag>
            </Space>
          </li>
        ))}
      </ol>
      {truncated ? (
        <Alert
          data-testid="degrade-events-truncated"
          type="info"
          showIcon
          message={t("system.events_truncated", {
            max: MAX_VISIBLE_EVENTS,
            total: events.length,
          })}
        />
      ) : null}
    </Space>
  );
}

function ModelTable({ models }: { models: Schemas["ModelVersion"][] }) {
  const { t } = useI18n();
  if (models.length === 0) {
    return (
      <div data-testid="models-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t("system.models_empty")} />
      </div>
    );
  }

  return (
    <table data-testid="model-table" style={{ width: "100%", borderCollapse: "collapse" }}>
      <thead>
        <tr>
          <th style={tableHeadCell}>{t("system.col_code")}</th>
          <th style={tableHeadCell}>{t("system.col_kind")}</th>
          <th style={tableHeadCell}>{t("system.col_provider")}</th>
          <th style={tableHeadCell}>{t("system.col_model")}</th>
          <th style={tableHeadCell}>{t("system.col_context")}</th>
          <th style={tableHeadCell}>{t("system.col_status")}</th>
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
              <td style={tableCell}>{t(MODEL_KIND_LABELS[model.kind] ?? model.kind)}</td>
              <td style={tableCell}>{t(MODEL_PROVIDER_LABELS[model.provider] ?? model.provider)}</td>
              <td style={tableCell}>{model.model_name}</td>
              <td style={tableCell}>{model.context_budget_tokens.toLocaleString()}</td>
              <td style={tableCell}>
                <Tag color={status?.color ?? "default"}>
                  {status ? t(status.label) : model.status}
                </Tag>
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
  const { t } = useI18n();
  if (routes.length === 0) {
    return (
      <div data-testid="routes-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t("system.routes_empty")} />
      </div>
    );
  }

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Alert
        type="info"
        showIcon
        message={t("system.routes_private_warning_title")}
        description={t("system.routes_private_warning_desc")}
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
  const { t } = useI18n();
  const { token } = theme.useToken();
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
      style={{ border: `1px solid ${token.colorBorderSecondary}`, borderRadius: 6, padding: 12 }}
    >
      <Space direction="vertical" size="small" style={{ width: "100%" }}>
        <Space wrap size="small">
          <Typography.Text strong>
            {t(ROUTE_PURPOSE_LABELS[route.purpose] ?? route.purpose)}
          </Typography.Text>
          <Tag color={privateRoute ? "red" : "blue"}>
            {t(DATA_CLASS_LABELS[route.data_class] ?? route.data_class)}
          </Tag>
          {cloudPrimary ? (
            <Tag data-testid={`route-cloud-warning-${route.purpose}-${route.data_class}`} color="red">
              {t("system.route_cloud_primary")}
            </Tag>
          ) : null}
        </Space>

        <Space wrap size="middle" align="end">
          <label style={{ display: "block" }}>
            <Typography.Text>{t("system.route_primary")}</Typography.Text>
            <select
              data-testid={`route-primary-${route.purpose}-${route.data_class}`}
              aria-label={t("system.route_primary_aria", {
                purpose: t(ROUTE_PURPOSE_LABELS[route.purpose] ?? route.purpose),
              })}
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
                    title={blocked ? t("system.route_private_blocked") : undefined}
                  >
                    {model.code} · {t(MODEL_PROVIDER_LABELS[model.provider] ?? model.provider)}
                  </option>
                );
              })}
            </select>
          </label>

          <label style={{ display: "block" }}>
            <Typography.Text>{t("system.route_fallback")}</Typography.Text>
            <select
              data-testid={`route-fallback-${route.purpose}-${route.data_class}`}
              aria-label={t("system.route_fallback_aria", {
                purpose: t(ROUTE_PURPOSE_LABELS[route.purpose] ?? route.purpose),
              })}
              value={fallbackId}
              onChange={(event) => {
                setFallbackId(event.target.value);
                setSaved(false);
              }}
              style={{ display: "block", minWidth: 280, marginTop: 4, padding: "4px 8px" }}
            >
              <option value="">{t("system.route_none")}</option>
              {models.map((model) => {
                const blocked = privateRoute && !isLocalProvider(model.provider);
                return (
                  <option
                    key={model.id}
                    value={model.id}
                    data-testid={`${optionId(model.id)}-fallback`}
                    disabled={blocked}
                    title={blocked ? t("system.route_private_blocked") : undefined}
                  >
                    {model.code} · {t(MODEL_PROVIDER_LABELS[model.provider] ?? model.provider)}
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
            {t("system.route_save")}
          </Button>
        </Space>

        {privateRoute ? (
          <Typography.Text
            data-testid={`route-private-note-${route.purpose}`}
            type="secondary"
          >
            {t("system.route_private_note")}
          </Typography.Text>
        ) : null}
        {save.isError ? <ProblemAlert error={save.error} /> : null}
        {saved ? (
          <Alert
            data-testid={`route-save-success-${route.purpose}-${route.data_class}`}
            type="success"
            showIcon
            message={t("system.route_saved")}
          />
        ) : null}
      </Space>
    </div>
  );
}

function FaultInjectionCard() {
  const { t } = useI18n();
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
      setValidationError(t("system.fault_duration_invalid"));
      return;
    }
    setValidationError(null);
    setCreated(null);
    create.mutate({ component, mode, duration_s: duration });
  };

  return (
    <Card data-testid="fault-form-card" size="small" title={t("system.fault_card")}>
      <form data-testid="fault-form" onSubmit={submit}>
        <Space direction="vertical" size="small" style={{ width: "100%" }}>
          <Alert
            type="warning"
            showIcon
            message={t("system.fault_warning_title")}
            description={t("system.fault_warning_desc")}
          />

          <Space wrap size="middle" align="end">
            <label style={{ display: "block" }}>
              <Typography.Text>{t("system.fault_component_label")}</Typography.Text>
              <select
                data-testid="fault-component"
                aria-label={t("system.fault_component_aria")}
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
              <Typography.Text>{t("system.fault_mode_label")}</Typography.Text>
              <select
                data-testid="fault-mode"
                aria-label={t("system.fault_mode_aria")}
                value={mode}
                onChange={(event) => setMode(event.target.value as (typeof FAULT_MODES)[number])}
                style={{ display: "block", width: 200, marginTop: 4, padding: "4px 8px" }}
              >
                {FAULT_MODES.map((item) => (
                  <option key={item} value={item}>
                    {t(FAULT_MODE_LABELS[item])}
                  </option>
                ))}
              </select>
            </label>

            <label style={{ display: "block" }}>
              <Typography.Text>{t("system.fault_duration_label")}</Typography.Text>
              <div style={{ marginTop: 4 }}>
                <InputNumber
                  data-testid="fault-duration"
                  aria-label={t("system.fault_duration_aria")}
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
              message={t("system.fault_success")}
              description={t("system.fault_success_desc", {
                component: created.component,
                mode: created.mode,
                until: formatDateTime(created.active_until),
              })}
            />
          ) : null}

          <Button type="primary" htmlType="submit" data-testid="fault-submit" loading={create.isPending}>
            {t("system.fault_create")}
          </Button>
        </Space>
      </form>
    </Card>
  );
}

export default SystemPage;
