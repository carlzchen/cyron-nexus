import { useState } from "react";
import type { FormEvent } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Drawer,
  Empty,
  Input,
  Radio,
  Row,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
} from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap, type Schemas } from "@/api/client";
import { ProblemAlert, StatusTag } from "@/components";
import { useI18n } from "@/i18n";
import {
  EVAL_SUITES,
  SUITE_LABELS,
  formatCaseValue,
  formatDateTime,
  formatMetricValue,
  metricStatus,
  trendSeries,
} from "./format";

export type EvalPageProps = {
  /** Poll cadence while a run is running; tests shorten it. */
  pollIntervalMs?: number;
};

type CaseFilter = "all" | "failed";

/** Evaluation panel: SC cards, per-suite trends, run history, trigger, detail. */
export default function EvalPage({ pollIntervalMs = 1000 }: EvalPageProps) {
  const queryClient = useQueryClient();
  const { t } = useI18n();
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [suite, setSuite] = useState<Schemas["EvalSuite"]>("E1");
  const [datasetVersion, setDatasetVersion] = useState("");
  const [modelVersionId, setModelVersionId] = useState("");
  const [triggerValidation, setTriggerValidation] = useState<string | null>(null);

  const summaryQuery = useQuery({
    queryKey: ["eval-summary"],
    queryFn: async (): Promise<Schemas["EvalSummary"]> =>
      unwrap(await api.GET("/eval/summary")),
  });

  const runsQuery = useQuery({
    queryKey: ["eval-runs"],
    queryFn: async (): Promise<Schemas["EvalRunPage"]> =>
      unwrap(await api.GET("/eval/runs", { params: { query: { page: 1, size: 20 } } })),
    refetchInterval: (query) =>
      query.state.data?.items.some((run) => run.status === "running") ? pollIntervalMs : false,
  });

  const trigger = useMutation({
    mutationFn: async (body: Schemas["EvalRunCreate"]): Promise<Schemas["EvalRun"]> =>
      unwrap(await api.POST("/eval/runs", { body })),
    onSuccess: async (run) => {
      // Show the new run immediately at the top of the history, then let the
      // refetchInterval poll it until it reaches a terminal status.
      queryClient.setQueryData<Schemas["EvalRunPage"]>(["eval-runs"], (current) => {
        if (!current) return current;
        const withoutRun = current.items.filter((item) => item.id !== run.id);
        return { ...current, items: [run, ...withoutRun], total: current.total + 1 };
      });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["eval-runs"] }),
        queryClient.invalidateQueries({ queryKey: ["eval-summary"] }),
      ]);
    },
  });

  const submitTrigger = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (trigger.isPending) return;

    const version = datasetVersion.trim();
    if (version === "") {
      setTriggerValidation(t("eval.dataset_required"));
      return;
    }
    setTriggerValidation(null);

    const body: Schemas["EvalRunCreate"] = { suite, dataset_version: version };
    const modelVersion = modelVersionId.trim();
    if (modelVersion !== "") body.model_version_id = modelVersion;
    trigger.mutate(body);
  };

  const summary = summaryQuery.data;
  const noEvalData =
    summary !== undefined && summary.sc.length === 0 && summary.suites.length === 0;
  const runs = runsQuery.data?.items ?? [];

  return (
    <div data-testid="page-eval" style={{ maxWidth: 1200, margin: "0 auto" }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div>
          <Typography.Title level={3} style={{ marginBottom: 4 }}>
            {t("eval.title")}
          </Typography.Title>
          <Typography.Text type="secondary">{t("eval.subtitle")}</Typography.Text>
        </div>

        <Card data-testid="eval-trigger" size="small" title={t("eval.trigger_card")}>
          <form onSubmit={submitTrigger}>
            <Space wrap size={12} align="end">
              <label style={{ display: "block" }}>
                <Typography.Text>{t("eval.suite_label")}</Typography.Text>
                <select
                  data-testid="eval-suite-select"
                  value={suite}
                  onChange={(event) => setSuite(event.target.value as Schemas["EvalSuite"])}
                  style={{ display: "block", width: 180, marginTop: 4, padding: "4px 8px" }}
                >
                  {EVAL_SUITES.map((item) => (
                    <option key={item} value={item}>
                      {item} · {t(SUITE_LABELS[item])}
                    </option>
                  ))}
                </select>
              </label>

              <label style={{ display: "block" }}>
                <Typography.Text>{t("eval.dataset_label")}</Typography.Text>
                <Input
                  data-testid="eval-dataset-version"
                  value={datasetVersion}
                  placeholder={t("eval.dataset_placeholder")}
                  maxLength={40}
                  onChange={(event) => setDatasetVersion(event.target.value)}
                  style={{ display: "block", width: 200, marginTop: 4 }}
                />
              </label>

              <label style={{ display: "block" }}>
                <Typography.Text>{t("eval.model_label")}</Typography.Text>
                <Input
                  data-testid="eval-model-version"
                  value={modelVersionId}
                  placeholder="model_version_id"
                  onChange={(event) => setModelVersionId(event.target.value)}
                  style={{ display: "block", width: 280, marginTop: 4 }}
                />
              </label>

              <Button
                type="primary"
                htmlType="submit"
                data-testid="eval-trigger-submit"
                loading={trigger.isPending}
                disabled={trigger.isPending}
              >
                {t("eval.trigger_submit")}
              </Button>
            </Space>

            {triggerValidation !== null ? (
              <Alert
                data-testid="eval-trigger-validation"
                type="error"
                showIcon
                message={triggerValidation}
                style={{ marginTop: 12 }}
              />
            ) : null}

            {trigger.isError ? (
              <div style={{ marginTop: 12 }}>
                <ProblemAlert error={trigger.error} />
              </div>
            ) : null}

            {trigger.isSuccess ? (
              <Alert
                data-testid="eval-trigger-success"
                type="success"
                showIcon
                message={t("eval.trigger_success", {
                  suite: trigger.data.suite,
                  dataset: trigger.data.dataset_version,
                })}
                style={{ marginTop: 12 }}
              />
            ) : null}
          </form>
        </Card>

        {summaryQuery.isPending ? (
          <div data-testid="eval-summary-loading">
            <Spin /> <Typography.Text type="secondary">{t("eval.loading_summary")}</Typography.Text>
          </div>
        ) : null}

        {summaryQuery.isError ? <ProblemAlert error={summaryQuery.error} /> : null}

        {noEvalData ? (
          <Empty data-testid="eval-empty" description={t("eval.empty")} />
        ) : null}

        {summary !== undefined && !noEvalData ? (
          <section data-testid="eval-sc-section">
            <Typography.Title level={4} style={{ marginTop: 0 }}>
              {t("eval.sc_section")}
            </Typography.Title>
            <Row gutter={[16, 16]}>
              {summary.sc.map((metric) => {
                const status = metricStatus(metric.passed);
                return (
                  <Col key={metric.key} xs={24} sm={12} lg={6}>
                    <Card data-testid={`sc-card-${metric.key}`} size="small">
                      <Space direction="vertical" size={2} style={{ width: "100%" }}>
                        <Typography.Text type="secondary">{metric.label}</Typography.Text>
                        <Typography.Title
                          level={3}
                          data-testid={`sc-value-${metric.key}`}
                          style={{ margin: 0 }}
                        >
                          {formatMetricValue(metric.value)}
                        </Typography.Title>
                        <Typography.Text type="secondary">
                          {t("eval.target", { target: metric.target ?? "—" })}
                        </Typography.Text>
                        <Tag data-testid={`sc-status-${metric.key}`} color={status.color}>
                          {t(status.label)}
                        </Tag>
                      </Space>
                    </Card>
                  </Col>
                );
              })}
            </Row>
          </section>
        ) : null}

        {summary !== undefined && summary.suites.length > 0 ? (
          <section data-testid="eval-trend-section">
            <Typography.Title level={4} style={{ marginTop: 0 }}>
              {t("eval.trend_section")}
            </Typography.Title>
            <Row gutter={[16, 16]}>
              {summary.suites.map((entry) => (
                <Col key={entry.suite} xs={24} md={12} xl={8}>
                  <TrendCard entry={entry} />
                </Col>
              ))}
            </Row>
          </section>
        ) : null}

        <Card data-testid="eval-runs-card" size="small" title={t("eval.runs_card")}>
          {runsQuery.isPending ? (
            <div data-testid="eval-runs-loading">
              <Spin /> <Typography.Text type="secondary">{t("eval.loading_runs")}</Typography.Text>
            </div>
          ) : null}

          {runsQuery.isError ? <ProblemAlert error={runsQuery.error} /> : null}

          {runsQuery.isSuccess && runs.length === 0 ? (
            <Empty
              data-testid="eval-runs-empty"
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={t("eval.empty")}
            />
          ) : null}

          {runs.length > 0 ? (
            <Table<Schemas["EvalRun"]>
              data-testid="eval-run-table"
              rowKey="id"
              size="small"
              pagination={false}
              dataSource={runs}
              columns={[
                {
                  title: "suite",
                  dataIndex: "suite",
                  render: (value: Schemas["EvalSuite"], record) => (
                    <span data-testid={`eval-run-suite-${record.id}`}>
                      <Typography.Text strong>{value}</Typography.Text>{" "}
                      <Typography.Text type="secondary">{t(SUITE_LABELS[value])}</Typography.Text>
                    </span>
                  ),
                },
                { title: t("eval.col_dataset"), dataIndex: "dataset_version" },
                {
                  title: t("eval.col_status"),
                  dataIndex: "status",
                  render: (value: string, record) => (
                    <span data-testid={`eval-run-status-${record.id}`}>
                      <StatusTag status={value} />
                    </span>
                  ),
                },
                {
                  title: t("eval.col_started"),
                  dataIndex: "started_at",
                  render: (value: string) => formatDateTime(value),
                },
                {
                  title: "",
                  key: "actions",
                  render: (_value, record) => (
                    <Button
                      type="link"
                      data-testid={`eval-run-open-${record.id}`}
                      onClick={() => setSelectedRunId(record.id)}
                    >
                      {t("eval.open")}
                    </Button>
                  ),
                },
              ]}
            />
          ) : null}
        </Card>
      </Space>

      {selectedRunId !== null ? (
        <EvalRunDrawer
          runId={selectedRunId}
          pollIntervalMs={pollIntervalMs}
          onClose={() => setSelectedRunId(null)}
        />
      ) : null}
    </div>
  );
}

function TrendCard({ entry }: { entry: Schemas["EvalSummary"]["suites"][number] }) {
  const { t } = useI18n();
  const { metric_key: metricKey, points } = trendSeries(entry);
  const latest = entry.latest_run;

  return (
    <Card
      data-testid={`trend-card-${entry.suite}`}
      size="small"
      title={`${entry.suite} · ${t(SUITE_LABELS[entry.suite])}`}
      extra={
        <Typography.Text type="secondary">
          {latest ? formatDateTime(latest.started_at) : t("eval.no_runs")}
        </Typography.Text>
      }
    >
      {metricKey === null || points.length === 0 ? (
        <Empty
          data-testid={`trend-empty-${entry.suite}`}
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={t("eval.no_trend")}
        />
      ) : (
        <Space direction="vertical" size={4} style={{ width: "100%" }}>
          <Typography.Text type="secondary">
            {metricKey} · {t("eval.latest", { value: formatMetricValue(points[points.length - 1].value) })}
          </Typography.Text>
          <TrendChart suite={entry.suite} points={points} />
        </Space>
      )}
    </Card>
  );
}

function TrendChart({
  suite,
  points,
}: {
  suite: Schemas["EvalSuite"];
  points: { started_at: string; value: number }[];
}) {
  const { t } = useI18n();
  const width = 280;
  const height = 88;
  const padding = 8;
  const values = points.map((point) => point.value);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || Math.abs(max) || 1;
  const x = (index: number) =>
    points.length === 1 ? width / 2 : padding + (index * (width - 2 * padding)) / (points.length - 1);
  const y = (value: number) => padding + (1 - (value - min) / span) * (height - 2 * padding);
  const polyline = points.map((point, index) => `${x(index)},${y(point.value)}`).join(" ");

  return (
    <svg
      data-testid={`trend-${suite}`}
      role="img"
      aria-label={t("eval.trend_aria", { suite })}
      viewBox={`0 0 ${width} ${height}`}
      width="100%"
      height={100}
    >
      <polyline
        data-testid={`trend-line-${suite}`}
        points={polyline}
        fill="none"
        stroke="#1677ff"
        strokeWidth={2}
      />
      {points.map((point, index) => (
        <circle
          key={`${point.started_at}-${index}`}
          data-testid={`trend-point-${suite}-${index}`}
          cx={x(index)}
          cy={y(point.value)}
          r={3}
          fill="#1677ff"
        />
      ))}
    </svg>
  );
}

function EvalRunDrawer({
  runId,
  pollIntervalMs,
  onClose,
}: {
  runId: string;
  pollIntervalMs: number;
  onClose: () => void;
}) {
  const { t } = useI18n();
  const detailQuery = useQuery({
    queryKey: ["eval-run", runId],
    queryFn: async (): Promise<Schemas["EvalRunDetail"]> =>
      unwrap(await api.GET("/eval/runs/{run_id}", { params: { path: { run_id: runId } } })),
    refetchInterval: (query) =>
      query.state.data?.status === "running" ? pollIntervalMs : false,
  });

  return (
    <Drawer
      open
      width={900}
      onClose={onClose}
      title={t("eval.drawer_title")}
      data-testid="eval-run-drawer"
    >
      {detailQuery.isPending ? (
        <div data-testid="eval-run-detail-loading">
          <Spin /> <Typography.Text type="secondary">{t("eval.loading_detail")}</Typography.Text>
        </div>
      ) : null}
      {detailQuery.isError ? <ProblemAlert error={detailQuery.error} /> : null}
      {detailQuery.isSuccess ? <EvalRunDetailContent detail={detailQuery.data} /> : null}
    </Drawer>
  );
}

function EvalRunDetailContent({ detail }: { detail: Schemas["EvalRunDetail"] }) {
  const { t } = useI18n();
  const [filter, setFilter] = useState<CaseFilter>("all");
  const cases = detail.cases;
  const failedCount = cases.filter((item) => !item.passed).length;
  const visibleCases = filter === "failed" ? cases.filter((item) => !item.passed) : cases;
  const metrics = Object.entries(detail.metrics ?? {});

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Space wrap size={8}>
        <Tag color="blue">
          {detail.suite} · {t(SUITE_LABELS[detail.suite])}
        </Tag>
        <StatusTag status={detail.status} />
        <Tag>{t("eval.dataset_tag", { version: detail.dataset_version })}</Tag>
        <Tag>
          {detail.model_version_id
            ? t("eval.model_tag", { id: detail.model_version_id })
            : t("eval.no_model")}
        </Tag>
        <Typography.Text type="secondary">
          {formatDateTime(detail.started_at)}
          {detail.finished_at ? ` → ${formatDateTime(detail.finished_at)}` : ""}
        </Typography.Text>
      </Space>

      <section>
        <Typography.Title level={5}>{t("eval.metrics_section")}</Typography.Title>
        {metrics.length === 0 ? (
          <Typography.Text type="secondary">{t("eval.no_metrics")}</Typography.Text>
        ) : (
          <Table<{ key: string; value: unknown }>
            data-testid="eval-run-metrics"
            rowKey="key"
            size="small"
            pagination={false}
            dataSource={metrics.map(([key, value]) => ({ key, value }))}
            columns={[
              { title: t("eval.col_metric"), dataIndex: "key" },
              {
                title: t("eval.col_value"),
                key: "value",
                render: (_value, record) => (
                  <span data-testid={`eval-metric-value-${record.key}`}>
                    {formatMetricValue(record.value)}
                  </span>
                ),
              },
            ]}
          />
        )}
      </section>

      <section>
        <Space wrap size={12} align="center" style={{ justifyContent: "space-between", width: "100%" }}>
          <Typography.Title level={5} style={{ margin: 0 }}>
            {t("eval.cases_section")}
          </Typography.Title>
          <Radio.Group
            data-testid="eval-case-filter"
            optionType="button"
            value={filter}
            options={[
              { value: "all", label: t("eval.filter_all") },
              { value: "failed", label: t("eval.filter_failed") },
            ]}
            onChange={(event) => setFilter(event.target.value as CaseFilter)}
          />
        </Space>
        <Typography.Text type="secondary" data-testid="eval-case-count">
          {t("eval.case_count", { total: cases.length, failed: failedCount })}
        </Typography.Text>

        <Table<Schemas["EvalCase"]>
          data-testid="eval-case-table"
          rowKey="case_key"
          size="small"
          pagination={false}
          dataSource={visibleCases}
          locale={{
            emptyText: filter === "failed" ? t("eval.case_empty_failed") : t("eval.case_empty_all"),
          }}
          columns={[
            {
              title: "case_key",
              dataIndex: "case_key",
              render: (value: string) => (
                <span data-testid={`case-key-${value}`}>{value}</span>
              ),
            },
            {
              title: t("eval.col_expected"),
              dataIndex: "expected",
              render: (value: unknown, record) => (
                <CollapsibleText
                  testId={`case-expected-${record.case_key}`}
                  text={formatCaseValue(value)}
                />
              ),
            },
            {
              title: t("eval.col_actual"),
              dataIndex: "actual",
              render: (value: unknown, record) => (
                <CollapsibleText
                  testId={`case-actual-${record.case_key}`}
                  text={formatCaseValue(value)}
                />
              ),
            },
            {
              title: t("eval.col_result"),
              dataIndex: "passed",
              render: (value: boolean, record) => (
                <Tag
                  data-testid={`case-passed-${record.case_key}`}
                  color={value ? "green" : "red"}
                >
                  {value ? t("eval.passed") : t("eval.not_passed")}
                </Tag>
              ),
            },
            {
              title: "note",
              dataIndex: "note",
              render: (value: string | null | undefined, record) =>
                value ? (
                  <CollapsibleText testId={`case-note-${record.case_key}`} text={value} />
                ) : (
                  <span data-testid={`case-note-${record.case_key}`}>—</span>
                ),
            },
          ]}
        />
      </section>
    </Space>
  );
}

/**
 * Collapse long case text so one runaway extraction does not blow up the
 * table; the full value stays one click away.
 */
function CollapsibleText({
  text,
  testId,
  limit = 80,
}: {
  text: string;
  testId: string;
  limit?: number;
}) {
  const { t } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const isLong = text.length > limit;

  return (
    <div data-testid={testId}>
      <span style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
        {isLong && !expanded ? `${text.slice(0, limit)}…` : text}
      </span>
      {isLong ? (
        <Button
          type="link"
          size="small"
          data-testid={`${testId}-toggle`}
          onClick={() => setExpanded((current) => !current)}
        >
          {expanded ? t("eval.collapse") : t("eval.expand")}
        </Button>
      ) : null}
    </div>
  );
}
