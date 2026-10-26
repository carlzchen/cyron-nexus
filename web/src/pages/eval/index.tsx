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
      setTriggerValidation("请填写数据集版本");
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
            评测面板
          </Typography.Title>
          <Typography.Text type="secondary">
            SC-1～SC-4 的最新结果、每个 suite 的历史趋势与逐例期望 / 实际对比。
          </Typography.Text>
        </div>

        <Card data-testid="eval-trigger" size="small" title="触发评测">
          <form onSubmit={submitTrigger}>
            <Space wrap size={12} align="end">
              <label style={{ display: "block" }}>
                <Typography.Text>评测 suite</Typography.Text>
                <select
                  data-testid="eval-suite-select"
                  value={suite}
                  onChange={(event) => setSuite(event.target.value as Schemas["EvalSuite"])}
                  style={{ display: "block", width: 180, marginTop: 4, padding: "4px 8px" }}
                >
                  {EVAL_SUITES.map((item) => (
                    <option key={item} value={item}>
                      {item} · {SUITE_LABELS[item]}
                    </option>
                  ))}
                </select>
              </label>

              <label style={{ display: "block" }}>
                <Typography.Text>数据集版本</Typography.Text>
                <Input
                  data-testid="eval-dataset-version"
                  value={datasetVersion}
                  placeholder="如 2026-10"
                  maxLength={40}
                  onChange={(event) => setDatasetVersion(event.target.value)}
                  style={{ display: "block", width: 200, marginTop: 4 }}
                />
              </label>

              <label style={{ display: "block" }}>
                <Typography.Text>模型版本（可选）</Typography.Text>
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
                触发评测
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
                message={`已提交评测 ${trigger.data.suite}（数据集 ${trigger.data.dataset_version}）`}
                style={{ marginTop: 12 }}
              />
            ) : null}
          </form>
        </Card>

        {summaryQuery.isPending ? (
          <div data-testid="eval-summary-loading">
            <Spin /> <Typography.Text type="secondary">加载评测结果…</Typography.Text>
          </div>
        ) : null}

        {summaryQuery.isError ? <ProblemAlert error={summaryQuery.error} /> : null}

        {noEvalData ? (
          <Empty data-testid="eval-empty" description="还没有评测结果" />
        ) : null}

        {summary !== undefined && !noEvalData ? (
          <section data-testid="eval-sc-section">
            <Typography.Title level={4} style={{ marginTop: 0 }}>
              达标情况（SC-1～SC-4）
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
                          目标：{metric.target ?? "—"}
                        </Typography.Text>
                        <Tag data-testid={`sc-status-${metric.key}`} color={status.color}>
                          {status.label}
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
              历史趋势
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

        <Card data-testid="eval-runs-card" size="small" title="运行历史">
          {runsQuery.isPending ? (
            <div data-testid="eval-runs-loading">
              <Spin /> <Typography.Text type="secondary">加载运行历史…</Typography.Text>
            </div>
          ) : null}

          {runsQuery.isError ? <ProblemAlert error={runsQuery.error} /> : null}

          {runsQuery.isSuccess && runs.length === 0 ? (
            <Empty
              data-testid="eval-runs-empty"
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="还没有评测结果"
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
                      <Typography.Text type="secondary">{SUITE_LABELS[value]}</Typography.Text>
                    </span>
                  ),
                },
                { title: "数据集版本", dataIndex: "dataset_version" },
                {
                  title: "状态",
                  dataIndex: "status",
                  render: (value: string, record) => (
                    <span data-testid={`eval-run-status-${record.id}`}>
                      <StatusTag status={value} />
                    </span>
                  ),
                },
                {
                  title: "开始时间",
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
                      查看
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
  const { metric_key: metricKey, points } = trendSeries(entry);
  const latest = entry.latest_run;

  return (
    <Card
      data-testid={`trend-card-${entry.suite}`}
      size="small"
      title={`${entry.suite} · ${SUITE_LABELS[entry.suite]}`}
      extra={
        <Typography.Text type="secondary">
          {latest ? formatDateTime(latest.started_at) : "暂无运行"}
        </Typography.Text>
      }
    >
      {metricKey === null || points.length === 0 ? (
        <Empty
          data-testid={`trend-empty-${entry.suite}`}
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description="暂无趋势"
        />
      ) : (
        <Space direction="vertical" size={4} style={{ width: "100%" }}>
          <Typography.Text type="secondary">
            {metricKey} · 最新 {formatMetricValue(points[points.length - 1].value)}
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
      aria-label={`${suite} 趋势`}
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
      title="评测详情"
      data-testid="eval-run-drawer"
    >
      {detailQuery.isPending ? (
        <div data-testid="eval-run-detail-loading">
          <Spin /> <Typography.Text type="secondary">加载评测详情…</Typography.Text>
        </div>
      ) : null}
      {detailQuery.isError ? <ProblemAlert error={detailQuery.error} /> : null}
      {detailQuery.isSuccess ? <EvalRunDetailContent detail={detailQuery.data} /> : null}
    </Drawer>
  );
}

function EvalRunDetailContent({ detail }: { detail: Schemas["EvalRunDetail"] }) {
  const [filter, setFilter] = useState<CaseFilter>("all");
  const cases = detail.cases;
  const failedCount = cases.filter((item) => !item.passed).length;
  const visibleCases = filter === "failed" ? cases.filter((item) => !item.passed) : cases;
  const metrics = Object.entries(detail.metrics ?? {});

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Space wrap size={8}>
        <Tag color="blue">
          {detail.suite} · {SUITE_LABELS[detail.suite]}
        </Tag>
        <StatusTag status={detail.status} />
        <Tag>数据集 {detail.dataset_version}</Tag>
        <Tag>{detail.model_version_id ? `模型 ${detail.model_version_id}` : "未指定模型版本"}</Tag>
        <Typography.Text type="secondary">
          {formatDateTime(detail.started_at)}
          {detail.finished_at ? ` → ${formatDateTime(detail.finished_at)}` : ""}
        </Typography.Text>
      </Space>

      <section>
        <Typography.Title level={5}>指标</Typography.Title>
        {metrics.length === 0 ? (
          <Typography.Text type="secondary">本次运行没有指标</Typography.Text>
        ) : (
          <Table<{ key: string; value: unknown }>
            data-testid="eval-run-metrics"
            rowKey="key"
            size="small"
            pagination={false}
            dataSource={metrics.map(([key, value]) => ({ key, value }))}
            columns={[
              { title: "指标", dataIndex: "key" },
              {
                title: "值",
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
            逐例结果
          </Typography.Title>
          <Radio.Group
            data-testid="eval-case-filter"
            optionType="button"
            value={filter}
            options={[
              { value: "all", label: "全部例" },
              { value: "failed", label: "仅失败例" },
            ]}
            onChange={(event) => setFilter(event.target.value as CaseFilter)}
          />
        </Space>
        <Typography.Text type="secondary" data-testid="eval-case-count">
          共 {cases.length} 例，失败 {failedCount} 例
        </Typography.Text>

        <Table<Schemas["EvalCase"]>
          data-testid="eval-case-table"
          rowKey="case_key"
          size="small"
          pagination={false}
          dataSource={visibleCases}
          locale={{ emptyText: filter === "failed" ? "没有失败例" : "没有逐例结果" }}
          columns={[
            {
              title: "case_key",
              dataIndex: "case_key",
              render: (value: string) => (
                <span data-testid={`case-key-${value}`}>{value}</span>
              ),
            },
            {
              title: "期望",
              dataIndex: "expected",
              render: (value: unknown, record) => (
                <CollapsibleText
                  testId={`case-expected-${record.case_key}`}
                  text={formatCaseValue(value)}
                />
              ),
            },
            {
              title: "实际",
              dataIndex: "actual",
              render: (value: unknown, record) => (
                <CollapsibleText
                  testId={`case-actual-${record.case_key}`}
                  text={formatCaseValue(value)}
                />
              ),
            },
            {
              title: "结果",
              dataIndex: "passed",
              render: (value: boolean, record) => (
                <Tag
                  data-testid={`case-passed-${record.case_key}`}
                  color={value ? "green" : "red"}
                >
                  {value ? "通过" : "未通过"}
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
          {expanded ? "收起" : "展开"}
        </Button>
      ) : null}
    </div>
  );
}
