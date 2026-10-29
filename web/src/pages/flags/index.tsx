import { useMemo, useState } from "react";
import type { FormEvent } from "react";
import {
  Alert,
  Button,
  Card,
  Drawer,
  Empty,
  Input,
  List,
  Radio,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
} from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { ProblemAlert, StatusTag } from "@/components";
import { useI18n } from "@/i18n";
import type { MessageKey } from "@/i18n/messages";
import { loadAllPages } from "@/api/pagination";
import {
  DISMISS_CATEGORIES,
  dismissCategoryLabel,
  entityPair,
  formatLayers,
  formatPath,
  problemCode,
  severityColor,
  severityRank,
} from "./format";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;


type ReviewDecision = Schemas["ReviewDecisionInput"];

type BatchAckResult = {
  acknowledged: number;
  failed: number;
  error: unknown | null;
};

/**
 * Keep partial batch results visible: annotate the first problem with the
 * success/failure tally so ProblemAlert shows both the counts and the code.
 */
function batchFailureProblem(result: BatchAckResult, t: (key: MessageKey, vars?: Record<string, string | number>) => string): unknown {
  const summary = t("flags.batch_summary", { ok: result.acknowledged, failed: result.failed });
  const error = result.error;
  if (typeof error === "object" && error !== null) {
    const problem = error as Partial<Schemas["Problem"]>;
    if (typeof problem.code === "string" && typeof problem.trace_id === "string") {
      return { ...problem, detail: problem.detail ? `${summary}：${problem.detail}` : summary };
    }
    const message = (error as { message?: unknown }).message;
    if (typeof message === "string" && message !== "") {
      return { ...(error as object), message: `${summary}：${message}` };
    }
  }
  return summary;
}

const HIT_DECISIONS: { value: ReviewDecision; label: MessageKey }[] = [
  { value: "confirm", label: "flags.decision_confirm" },
  { value: "dismiss", label: "flags.decision_dismiss" },
  { value: "comment", label: "flags.decision_comment" },
];

const INSUFFICIENT_DECISIONS: { value: ReviewDecision; label: MessageKey }[] = [
  { value: "acknowledge", label: "flags.decision_acknowledge" },
  { value: "comment", label: "flags.decision_comment" },
];

/** Flags page: grouped list (hit / data_insufficient), coverage on empty, detail drawer. */
export default function FlagsPage() {
  const { t } = useI18n();
  const { id } = useParams<{ id: string }>();
  const projectId = id ?? "";
  const validProject = UUID_RE.test(projectId);
  const [selectedFlagId, setSelectedFlagId] = useState<string | null>(null);
  const queryClient = useQueryClient();

  const flagsQuery = useQuery({
    queryKey: ["flags", projectId],
    queryFn: async (): Promise<Schemas["FlagPage"]> =>
      loadAllPages(async (page, size) =>
        unwrap(
          await api.GET("/projects/{project_id}/flags", {
            params: { path: { project_id: projectId }, query: { page, size } },
          }),
        ),
      ),
    enabled: validProject,
  });

  const flags = useMemo(() => flagsQuery.data?.items ?? [], [flagsQuery.data]);
  const hits = useMemo(
    () =>
      flags
        .filter((flag) => flag.outcome === "hit")
        .sort(
          (left, right) =>
            severityRank(left.severity) - severityRank(right.severity) ||
            left.created_at.localeCompare(right.created_at) ||
            left.rule_id.localeCompare(right.rule_id),
        ),
    [flags],
  );
  const insufficient = useMemo(
    () =>
      flags
        .filter((flag) => flag.outcome === "data_insufficient")
        .sort((left, right) => left.rule_id.localeCompare(right.rule_id) || left.id.localeCompare(right.id)),
    [flags],
  );
  const pendingInsufficient = insufficient.filter((flag) => flag.review_status === "open");

  const batchMutation = useMutation({
    mutationFn: async (): Promise<BatchAckResult> => {
      let acknowledged = 0;
      let failed = 0;
      let firstError: unknown | null = null;

      for (const flag of pendingInsufficient) {
        try {
          unwrap(
            await api.POST("/projects/{project_id}/flags/{flag_id}/reviews", {
              params: { path: { project_id: projectId, flag_id: flag.id } },
              body: { decision: "acknowledge", reason: "批量确认数据不足" },
            }),
          );
          acknowledged += 1;
        } catch (error) {
          failed += 1;
          if (firstError === null) firstError = error;
        }
      }

      return { acknowledged, failed, error: firstError };
    },
    onSettled: async () => {
      // Refresh even for partial failures so already-acknowledged rows update.
      await queryClient.invalidateQueries({ queryKey: ["flags", projectId] });
    },
  });

  const isEmpty = flagsQuery.isSuccess && (flagsQuery.data?.total ?? 0) === 0;

  return (
    <div data-testid="page-flags" style={{ maxWidth: 1200, margin: "0 auto" }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div>
          <Typography.Title level={3} style={{ marginBottom: 4 }}>
            {t("flags.title")}
          </Typography.Title>
          <Typography.Text type="secondary">
            {t("flags.subtitle")}
          </Typography.Text>
        </div>

        {!validProject ? (
          <Alert data-testid="flags-invalid-project" type="warning" showIcon message={t("flags.invalid_project")} />
        ) : null}

        {validProject && flagsQuery.isPending ? (
          <div data-testid="flags-loading">
            <Spin /> <Typography.Text type="secondary">{t("flags.loading")}</Typography.Text>
          </div>
        ) : null}

        {validProject && flagsQuery.isError ? <ProblemAlert error={flagsQuery.error} /> : null}

        {validProject && flagsQuery.isSuccess ? (
          isEmpty ? (
            <Space direction="vertical" size="middle" style={{ width: "100%" }}>
              <Empty data-testid="flags-empty" description={t("flags.empty")} />
              <CoverageCard projectId={projectId} />
            </Space>
          ) : (
            <Space direction="vertical" size="middle" style={{ width: "100%" }}>
              <Card data-testid="flags-hit-group" size="small" title={t("flags.hit_group", { count: hits.length })}>
                {hits.length === 0 ? (
                  <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t("flags.hit_empty")} />
                ) : (
                  <List
                    dataSource={hits}
                    renderItem={(flag) => (
                      <List.Item>
                        <div
                          data-testid={`flag-row-${flag.id}`}
                          role="button"
                          tabIndex={0}
                          onClick={() => setSelectedFlagId(flag.id)}
                          onKeyDown={(event) => {
                            if (event.key === "Enter" || event.key === " ") setSelectedFlagId(flag.id);
                          }}
                          style={{ width: "100%", cursor: "pointer" }}
                        >
                          <FlagSummary flag={flag} />
                        </div>
                      </List.Item>
                    )}
                  />
                )}
              </Card>

              <Card
                data-testid="flags-insufficient-group"
                size="small"
                title={t("flags.insufficient_group", { count: insufficient.length })}
                extra={
                  pendingInsufficient.length > 0 ? (
                    <Button
                      data-testid="batch-acknowledge"
                      loading={batchMutation.isPending}
                      onClick={() => batchMutation.mutate()}
                    >
                      {t("flags.batch_ack", { count: pendingInsufficient.length })}
                    </Button>
                  ) : null
                }
              >
                {batchMutation.isError ? (
                  <div style={{ marginBottom: 12 }}>
                    <ProblemAlert error={batchMutation.error} />
                  </div>
                ) : null}
                {batchMutation.isSuccess && batchMutation.data.failed > 0 ? (
                  <div data-testid="batch-acknowledge-error" style={{ marginBottom: 12 }}>
                    {problemCode(batchMutation.data.error) === "RULES_RERUNNING" ? (
                      <Alert
                        data-testid="flags-rules-rerunning"
                        type="warning"
                        showIcon
                        message={t("flags.rules_rerunning")}
                        style={{ marginBottom: 8 }}
                      />
                    ) : null}
                    <ProblemAlert error={batchFailureProblem(batchMutation.data, t)} />
                  </div>
                ) : null}
                {batchMutation.isSuccess && batchMutation.data.failed === 0 ? (
                  <Alert
                    data-testid="batch-acknowledge-success"
                    type="success"
                    showIcon
                    message={t("flags.batch_ack_success", { count: batchMutation.data.acknowledged })}
                    style={{ marginBottom: 12 }}
                  />
                ) : null}

                {insufficient.length === 0 ? (
                  <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t("flags.insufficient_empty")} />
                ) : (
                  <List
                    dataSource={insufficient}
                    renderItem={(flag) => (
                      <List.Item>
                        <div
                          data-testid={`flag-row-${flag.id}`}
                          role="button"
                          tabIndex={0}
                          onClick={() => setSelectedFlagId(flag.id)}
                          onKeyDown={(event) => {
                            if (event.key === "Enter" || event.key === " ") setSelectedFlagId(flag.id);
                          }}
                          style={{ width: "100%", cursor: "pointer" }}
                        >
                          <FlagSummary flag={flag} />
                        </div>
                      </List.Item>
                    )}
                  />
                )}
              </Card>
            </Space>
          )
        ) : null}
      </Space>

      {selectedFlagId !== null ? (
        <FlagDetailDrawer
          projectId={projectId}
          flagId={selectedFlagId}
          onClose={() => setSelectedFlagId(null)}
        />
      ) : null}
    </div>
  );
}

function FlagSummary({ flag }: { flag: Schemas["Flag"] }) {
  const { t } = useI18n();
  const entities = entityPair(flag.subject, flag.object);
  return (
    <Space direction="vertical" size={4} style={{ width: "100%" }}>
      <Space wrap size={8}>
        <Tag color={severityColor(flag.severity)}>{t(`flags.severity_${flag.severity}`)}</Tag>
        <Typography.Text strong>{flag.rule_id}</Typography.Text>
        <Typography.Text>{flag.title}</Typography.Text>
        <StatusTag status={flag.review_status} />
        {!flag.still_hit ? <Tag color="default">{t("flags.not_still_hit")}</Tag> : null}
      </Space>
      <Typography.Text type="secondary">
        {entities}
        {flag.missing_requirements.length > 0
          ? `${entities ? " · " : ""}${t("flags.missing_data", { items: flag.missing_requirements.join("、") })}`
          : ""}
      </Typography.Text>
    </Space>
  );
}

/** Rule coverage shown when the project has zero flags (AC2). */
function CoverageCard({ projectId }: { projectId: string }) {
  const { t } = useI18n();
  const coverageQuery = useQuery({
    queryKey: ["rule-run-latest", projectId],
    queryFn: async (): Promise<Schemas["RuleRunSummary"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/rule-runs/latest", {
          params: { path: { project_id: projectId } },
        }),
      ),
  });

  return (
    <Card data-testid="flags-coverage" size="small" title={t("flags.coverage_title")}>
      {coverageQuery.isPending ? (
        <div data-testid="coverage-loading">
          <Spin /> <Typography.Text type="secondary">{t("flags.coverage_loading")}</Typography.Text>
        </div>
      ) : null}

      {coverageQuery.isError ? (
        problemCode(coverageQuery.error) === "RULE_RUN_NOT_FOUND" ? (
          <Empty
            data-testid="coverage-empty"
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description={t("flags.coverage_empty")}
          />
        ) : (
          <ProblemAlert error={coverageQuery.error} />
        )
      ) : null}

      {coverageQuery.isSuccess ? (
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          <Space wrap size="large">
            <Typography.Text>
              {t("flags.coverage_ruleset", {
                code: coverageQuery.data.rule_set_code,
                version: coverageQuery.data.rule_set_version,
              })}
            </Typography.Text>
            <Typography.Text>
              {t("flags.coverage_backend", {
                backend: coverageQuery.data.backend === "neo4j" ? "Neo4j" : "PostgreSQL",
              })}
            </Typography.Text>
            <Typography.Text>{t("flags.coverage_degraded", { level: coverageQuery.data.degraded_level })}</Typography.Text>
          </Space>
          <Table<Schemas["RuleCoverage"]>
            data-testid="coverage-table"
            rowKey="rule_id"
            size="small"
            pagination={false}
            dataSource={coverageQuery.data.coverage}
            columns={[
              {
                title: t("flags.coverage_rule"),
                dataIndex: "rule_id",
                render: (_value, record) => (
                  <Space direction="vertical" size={0}>
                    <Typography.Text strong>{record.rule_id}</Typography.Text>
                    <Typography.Text type="secondary">{record.title}</Typography.Text>
                  </Space>
                ),
              },
              {
                title: t("flags.coverage_data"),
                key: "coverage",
                render: (_value, record) => (
                  <span data-testid={`coverage-${record.rule_id}`}>
                    {record.targets_with_data}/{record.targets}
                  </span>
                ),
              },
              { title: t("flags.coverage_hits"), dataIndex: "hits" },
              { title: t("flags.coverage_insufficient"), dataIndex: "data_insufficient" },
              {
                title: t("flags.coverage_layers"),
                key: "layers",
                render: (_value, record) => formatLayers(record.layers),
              },
            ]}
          />
        </Space>
      ) : null}
    </Card>
  );
}

function FlagDetailDrawer({
  projectId,
  flagId,
  onClose,
}: {
  projectId: string;
  flagId: string;
  onClose: () => void;
}) {
  const { t } = useI18n();
  const detailQuery = useQuery({
    queryKey: ["flag", projectId, flagId],
    queryFn: async (): Promise<Schemas["FlagDetail"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/flags/{flag_id}", {
          params: { path: { project_id: projectId, flag_id: flagId } },
        }),
      ),
  });

  return (
    <Drawer
      open
      width={760}
      onClose={onClose}
      title={detailQuery.data ? t("flags.detail_title", { rule: detailQuery.data.rule_id }) : t("flags.detail_generic")}
      data-testid="flag-detail-drawer"
    >
      {detailQuery.isPending ? (
        <div data-testid="flag-detail-loading">
          <Spin /> <Typography.Text type="secondary">{t("flags.detail_loading")}</Typography.Text>
        </div>
      ) : null}
      {detailQuery.isError ? <ProblemAlert error={detailQuery.error} /> : null}
      {detailQuery.isSuccess ? (
        <FlagDetailContent projectId={projectId} detail={detailQuery.data} />
      ) : null}
    </Drawer>
  );
}

function FlagDetailContent({ projectId, detail }: { projectId: string; detail: Schemas["FlagDetail"] }) {
  const { t } = useI18n();
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Space wrap size={8}>
        <Tag color={severityColor(detail.severity)}>{t(`flags.severity_${detail.severity}`)}</Tag>
        <StatusTag status={detail.review_status} />
        <Tag color={detail.outcome === "hit" ? "volcano" : "blue"}>
          {detail.outcome === "hit" ? t("flags.detail_hit") : t("flags.coverage_insufficient")}
        </Tag>
        <Tag>L{detail.degraded_level}</Tag>
        {detail.sac_refs.map((ref) => (
          <Tag key={ref} color="geekblue">
            {t("flags.detail_sac", { ref })}
          </Tag>
        ))}
      </Space>

      <Typography.Title level={5} style={{ margin: 0 }}>
        {detail.rule_id} · {detail.title}
      </Typography.Title>
      <Typography.Paragraph style={{ marginBottom: 0 }}>{detail.explanation}</Typography.Paragraph>

      {detail.missing_requirements.length > 0 ? (
        <Alert
          data-testid="flag-missing-requirements"
          type="warning"
          showIcon
          message={t("flags.missing_data", { items: detail.missing_requirements.join("、") })}
        />
      ) : null}

      <section>
        <Typography.Title level={5}>{t("flags.path")}</Typography.Title>
        {detail.path.length > 0 ? (
          <Typography.Paragraph data-testid="flag-path" style={{ marginBottom: 8, fontSize: 15 }}>
            {formatPath(detail.path, t)}
          </Typography.Paragraph>
        ) : (
          <Typography.Text type="secondary">{t("flags.no_path")}</Typography.Text>
        )}
        {detail.alt_paths.length > 0 ? (
          <ul style={{ margin: 0, paddingLeft: 20 }}>
            {detail.alt_paths.map((path, index) => (
              <li key={`alt-${index}`} data-testid={`flag-alt-path-${index}`}>
                {formatPath(path, t)}
              </li>
            ))}
          </ul>
        ) : null}
      </section>

      <section>
        <Typography.Title level={5}>{t("flags.evidence")}</Typography.Title>
        {detail.evidence.length === 0 ? (
          <Typography.Text type="secondary">{t("flags.no_evidence")}</Typography.Text>
        ) : (
          <List
            size="small"
            dataSource={detail.evidence}
            renderItem={(item, index) => (
              <List.Item key={item.fact_id ?? item.txn_id ?? `evidence-${index}`}>
                <Space direction="vertical" size={2} style={{ width: "100%" }}>
                  <Space wrap>
                    <Tag>{item.kind}</Tag>
                    {item.provider ? <Typography.Text type="secondary">{item.provider}</Typography.Text> : null}
                  </Space>
                  {item.quote ? (
                    <Typography.Paragraph
                      data-testid={`evidence-quote-${index}`}
                      style={{ marginBottom: 0 }}
                    >
                      “{item.quote.text}”（第 {item.quote.page_start}
                      {item.quote.page_end !== item.quote.page_start ? `-${item.quote.page_end}` : ""} 页）
                    </Typography.Paragraph>
                  ) : null}
                  {item.note ? <Typography.Text type="secondary">{item.note}</Typography.Text> : null}
                </Space>
              </List.Item>
            )}
          />
        )}
      </section>

      <section>
        <Typography.Title level={5}>{t("flags.reviews")}</Typography.Title>
        {detail.reviews.length === 0 ? (
          <Typography.Text type="secondary">{t("flags.no_reviews")}</Typography.Text>
        ) : (
          <List
            size="small"
            dataSource={detail.reviews}
            renderItem={(review) => (
              <List.Item key={review.id}>
                <Space direction="vertical" size={2} style={{ width: "100%" }}>
                  <Space wrap>
                    <Tag>{review.decision}</Tag>
                    <Typography.Text>{review.reviewer.display_name}</Typography.Text>
                    {review.dismiss_category ? (
                      <Typography.Text type="secondary">
                        {t(dismissCategoryLabel(review.dismiss_category))}
                      </Typography.Text>
                    ) : null}
                  </Space>
                  <Typography.Text>{review.reason}</Typography.Text>
                </Space>
              </List.Item>
            )}
          />
        )}
      </section>

      <FlagReviewForm key={detail.id} projectId={projectId} detail={detail} />
    </Space>
  );
}

function FlagReviewForm({ projectId, detail }: { projectId: string; detail: Schemas["FlagDetail"] }) {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const decisions = detail.outcome === "data_insufficient" ? INSUFFICIENT_DECISIONS : HIT_DECISIONS;
  const [decision, setDecision] = useState<ReviewDecision>(decisions[0].value);
  const [reason, setReason] = useState("");
  const [dismissCategory, setDismissCategory] = useState("");
  const [validationError, setValidationError] = useState<string | null>(null);

  const mutation = useMutation({
    mutationFn: async (body: Schemas["FlagReviewCreate"]): Promise<Schemas["Review"]> =>
      unwrap(
        await api.POST("/projects/{project_id}/flags/{flag_id}/reviews", {
          params: { path: { project_id: projectId, flag_id: detail.id } },
          body,
        }),
      ),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["flags", projectId] }),
        queryClient.invalidateQueries({ queryKey: ["flag", projectId, detail.id] }),
      ]);
    },
  });

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmed = reason.trim();
    if (trimmed === "") {
      setValidationError(t("flags.review_validation_comment"));
      return;
    }
    if (decision === "dismiss" && dismissCategory === "") {
      setValidationError(t("flags.review_validation_reason"));
      return;
    }
    setValidationError(null);

    const body: Schemas["FlagReviewCreate"] = { decision, reason: trimmed };
    if (decision === "dismiss") {
      body.dismiss_category = dismissCategory as Schemas["DismissCategory"];
    }
    mutation.mutate(body);
  };

  return (
    <Card size="small" title={t("flags.review_card")}>
      <form onSubmit={submit}>
        <Space direction="vertical" size="small" style={{ width: "100%" }}>
          <Radio.Group
            value={decision}
            onChange={(event) => setDecision(event.target.value as ReviewDecision)}
            options={decisions.map((item) => ({ value: item.value, label: t(item.label) }))}
          />

          <Input.TextArea
            data-testid="review-reason"
            rows={3}
            value={reason}
            placeholder={t("flags.review_comment_placeholder")}
            onChange={(event) => setReason(event.target.value)}
          />

          {decision === "dismiss" ? (
            <label style={{ display: "block" }}>
              <Typography.Text>{t("flags.review_reason")}</Typography.Text>
              <select
                data-testid="dismiss-category"
                value={dismissCategory}
                onChange={(event) => setDismissCategory(event.target.value)}
                style={{ display: "block", width: "100%", marginTop: 4, padding: "4px 8px" }}
              >
                <option value="">{t("flags.review_choose_reason")}</option>
                {DISMISS_CATEGORIES.map((category) => (
                  <option key={category.value} value={category.value}>
                    {t(category.label as MessageKey)}
                  </option>
                ))}
              </select>
            </label>
          ) : null}

          {validationError !== null ? (
            <Alert data-testid="review-validation" type="error" showIcon message={validationError} />
          ) : null}

          {mutation.isError ? (
            problemCode(mutation.error) === "RULES_RERUNNING" ? (
              <Alert
                data-testid="flag-review-rules-rerunning"
                type="warning"
                showIcon
                message={t("flags.rules_rerunning")}
              />
            ) : (
              <ProblemAlert error={mutation.error} />
            )
          ) : null}

          {mutation.isSuccess ? (
            <Alert data-testid="review-success" type="success" showIcon message={t("flags.review_success")} />
          ) : null}

          <Button type="primary" htmlType="submit" data-testid="review-submit" loading={mutation.isPending}>
            {t("flags.review_submit")}
          </Button>
        </Space>
      </form>
    </Card>
  );
}
