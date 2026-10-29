import { useState } from "react";
import type { FormEvent } from "react";
import { Alert, Button, Card, Drawer, Empty, Input, List, Radio, Space, Spin, Tag, Typography } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { ProblemAlert, StatusTag } from "@/components";
import { useI18n } from "@/i18n";
import { loadAllPages } from "@/api/pagination";
import {
  CANDIDATE_DECISIONS,
  CANDIDATE_KIND_LABELS,
  CANDIDATE_STATUS_OPTIONS,
  EVIDENCE_REASON_LABELS,
  formatConfidence,
  problemCode,
} from "./format";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

type StatusFilter = "all" | Schemas["CandidateStatus"];
type CandidateDecision = Schemas["CandidateReviewCreate"]["decision"];

/** Candidates page: review possible-same-person / same-company candidates. */
export default function CandidatesPage() {
  const { t } = useI18n();
  const { id } = useParams<{ id: string }>();
  const projectId = id ?? "";
  const validProject = UUID_RE.test(projectId);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [selected, setSelected] = useState<Schemas["Candidate"] | null>(null);

  const candidatesQuery = useQuery({
    queryKey: ["candidates", projectId, statusFilter],
    queryFn: async (): Promise<Schemas["CandidatePage"]> =>
      loadAllPages(async (page, size) => unwrap(
        await api.GET("/projects/{project_id}/candidates", {
          params: {
            path: { project_id: projectId },
            query: {
              status: statusFilter === "all" ? undefined : statusFilter,
              page,
              size,
            },
          },
        }),
      )),
    enabled: validProject,
  });

  return (
    <div data-testid="page-candidates" style={{ maxWidth: 1100, margin: "0 auto" }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div>
          <Typography.Title level={3} style={{ marginBottom: 4 }}>
            {t("candidates.title")}
          </Typography.Title>
          <Typography.Text type="secondary">{t("candidates.subtitle")}</Typography.Text>
        </div>

        <Radio.Group
          optionType="button"
          value={statusFilter}
          options={CANDIDATE_STATUS_OPTIONS.map((option) => ({ value: option.value, label: t(option.labelKey) }))}
          onChange={(event) => setStatusFilter(event.target.value as StatusFilter)}
        />

        {!validProject ? (
          <Alert
            data-testid="candidates-invalid-project"
            type="warning"
            showIcon
            message={t("candidates.invalid_project")}
          />
        ) : null}

        {validProject && candidatesQuery.isPending ? (
          <div data-testid="candidates-loading">
            <Spin /> <Typography.Text type="secondary">{t("candidates.loading")}</Typography.Text>
          </div>
        ) : null}

        {validProject && candidatesQuery.isError ? <ProblemAlert error={candidatesQuery.error} /> : null}

        {validProject && candidatesQuery.isSuccess ? (
          candidatesQuery.data.total === 0 ? (
            <Empty data-testid="candidates-empty" description={t("candidates.empty")} />
          ) : (
            <List
              dataSource={candidatesQuery.data.items}
              renderItem={(candidate) => (
                <List.Item>
                  <div
                    data-testid={`candidate-row-${candidate.id}`}
                    role="button"
                    tabIndex={0}
                    onClick={() => setSelected(candidate)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") setSelected(candidate);
                    }}
                    style={{ width: "100%", cursor: "pointer" }}
                  >
                    <CandidateSummary candidate={candidate} />
                  </div>
                </List.Item>
              )}
            />
          )
        ) : null}
      </Space>

      {selected !== null ? (
        <Drawer
          open
          width={640}
          onClose={() => setSelected(null)}
          title={t("candidates.detail_title")}
          data-testid="candidate-detail-drawer"
        >
          <CandidateReviewPanel
            key={selected.id}
            projectId={projectId}
            candidate={selected}
            onClose={() => setSelected(null)}
          />
        </Drawer>
      ) : null}
    </div>
  );
}

function CandidateSummary({ candidate }: { candidate: Schemas["Candidate"] }) {
  const { t } = useI18n();
  return (
    <Space direction="vertical" size={4} style={{ width: "100%" }}>
      <Space wrap size={8}>
        <Tag color="purple">{t(CANDIDATE_KIND_LABELS[candidate.kind])}</Tag>
        <Typography.Text strong>
          {candidate.entity_a.name} ↔ {candidate.entity_b.name}
        </Typography.Text>
        <StatusTag status={candidate.status} />
        <Tag color="blue">
          {t("candidates.confidence", { value: formatConfidence(candidate.confidence) })}
        </Tag>
      </Space>
      <Space wrap size={4}>
        {candidate.evidence.map((item, index) => (
          <Tag key={`${item.reason}-${index}`}>
            {t(EVIDENCE_REASON_LABELS[item.reason] ?? item.reason)}
          </Tag>
        ))}
      </Space>
    </Space>
  );
}

function CandidateReviewPanel({
  projectId,
  candidate,
  onClose,
}: {
  projectId: string;
  candidate: Schemas["Candidate"];
  onClose: () => void;
}) {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const [decision, setDecision] = useState<CandidateDecision>("confirm");
  const [reason, setReason] = useState("");
  const [validationError, setValidationError] = useState<string | null>(null);

  const mutation = useMutation({
    mutationFn: async (body: Schemas["CandidateReviewCreate"]): Promise<Schemas["CandidateReviewResult"]> =>
      unwrap(
        await api.POST("/projects/{project_id}/candidates/{candidate_id}/reviews", {
          params: { path: { project_id: projectId, candidate_id: candidate.id } },
          body,
        }),
      ),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["candidates", projectId] }),
        queryClient.invalidateQueries({ queryKey: ["flags", projectId] }),
      ]);
    },
  });

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmed = reason.trim();
    if (trimmed === "") {
      setValidationError(t("candidates.review_validation"));
      return;
    }
    setValidationError(null);
    mutation.mutate({ decision, reason: trimmed });
  };

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Space wrap size={8}>
        <Tag color="purple">{t(CANDIDATE_KIND_LABELS[candidate.kind])}</Tag>
        <StatusTag status={candidate.status} />
        <Tag color="blue">
          {t("candidates.confidence", { value: formatConfidence(candidate.confidence) })}
        </Tag>
      </Space>

      <Card size="small" title={t("candidates.entity_card")}>
        <Space direction="vertical" size={4}>
          <Typography.Text>
            {t("candidates.entity_a", {
              name: candidate.entity_a.name,
              kind: candidate.entity_a.kind,
            })}
          </Typography.Text>
          <Typography.Text>
            {t("candidates.entity_b", {
              name: candidate.entity_b.name,
              kind: candidate.entity_b.kind,
            })}
          </Typography.Text>
        </Space>
      </Card>

      <Card size="small" title={t("candidates.evidence_card")}>
        {candidate.evidence.length === 0 ? (
          <Typography.Text type="secondary">{t("candidates.no_evidence")}</Typography.Text>
        ) : (
          <List
            size="small"
            dataSource={candidate.evidence}
            renderItem={(item, index) => (
              <List.Item key={`${item.reason}-${index}`}>
                <Space direction="vertical" size={2}>
                  <Tag>{t(EVIDENCE_REASON_LABELS[item.reason] ?? item.reason)}</Tag>
                  {item.detail ? <Typography.Text>{item.detail}</Typography.Text> : null}
                  {item.fact_id ? (
                    <Typography.Text type="secondary">
                      {t("candidates.fact", { id: item.fact_id })}
                    </Typography.Text>
                  ) : null}
                </Space>
              </List.Item>
            )}
          />
        )}
      </Card>

      <Card size="small" title={t("candidates.review_card")}>
        <form onSubmit={submit}>
          <Space direction="vertical" size="small" style={{ width: "100%" }}>
            <Radio.Group
              value={decision}
              onChange={(event) => setDecision(event.target.value as CandidateDecision)}
              options={CANDIDATE_DECISIONS.map((option) => ({
                value: option.value,
                label: t(option.labelKey),
              }))}
            />

            <Input.TextArea
              data-testid="candidate-review-reason"
              rows={3}
              value={reason}
              placeholder={t("candidates.review_reason_placeholder")}
              onChange={(event) => setReason(event.target.value)}
            />

            {validationError !== null ? (
              <Alert
                data-testid="candidate-review-validation"
                type="error"
                showIcon
                message={validationError}
              />
            ) : null}

            {mutation.isError ? (
              problemCode(mutation.error) === "RULES_RERUNNING" ? (
                <Alert
                  data-testid="candidate-rules-rerunning"
                  type="warning"
                  showIcon
                  message={t("candidates.rules_rerunning")}
                />
              ) : (
                <ProblemAlert error={mutation.error} />
              )
            ) : null}

            {mutation.isSuccess ? (
              <Alert
                data-testid="candidate-review-result"
                type="success"
                showIcon
                message={t("candidates.review_success", {
                  created: mutation.data.flags_created,
                  retired: mutation.data.flags_retired,
                })}
              />
            ) : null}

            <Space>
              <Button
                type="primary"
                htmlType="submit"
                data-testid="candidate-review-submit"
                loading={mutation.isPending}
              >
                {t("candidates.review_submit")}
              </Button>
              <Button onClick={onClose} data-testid="candidate-review-close">
                {t("candidates.close")}
              </Button>
            </Space>
          </Space>
        </form>
      </Card>
    </Space>
  );
}
