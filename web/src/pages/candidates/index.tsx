import { useState } from "react";
import type { FormEvent } from "react";
import { Alert, Button, Card, Drawer, Empty, Input, List, Radio, Space, Spin, Tag, Typography } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { ProblemAlert, StatusTag } from "@/components";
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
const RULES_RERUNNING_MESSAGE = "规则重跑中，请稍后";

type StatusFilter = "all" | Schemas["CandidateStatus"];
type CandidateDecision = Schemas["CandidateReviewCreate"]["decision"];

/** Candidates page: review possible-same-person / same-company candidates. */
export default function CandidatesPage() {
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
            候选复核
          </Typography.Title>
          <Typography.Text type="secondary">
            疑似同一人 / 同一公司候选；确认后同步重跑规则并更新核查提示。
          </Typography.Text>
        </div>

        <Radio.Group
          optionType="button"
          value={statusFilter}
          options={CANDIDATE_STATUS_OPTIONS}
          onChange={(event) => setStatusFilter(event.target.value as StatusFilter)}
        />

        {!validProject ? (
          <Alert data-testid="candidates-invalid-project" type="warning" showIcon message="无效的项目 ID" />
        ) : null}

        {validProject && candidatesQuery.isPending ? (
          <div data-testid="candidates-loading">
            <Spin /> <Typography.Text type="secondary">加载候选…</Typography.Text>
          </div>
        ) : null}

        {validProject && candidatesQuery.isError ? <ProblemAlert error={candidatesQuery.error} /> : null}

        {validProject && candidatesQuery.isSuccess ? (
          candidatesQuery.data.total === 0 ? (
            <Empty data-testid="candidates-empty" description="没有候选记录" />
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
          title="候选复核"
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
  return (
    <Space direction="vertical" size={4} style={{ width: "100%" }}>
      <Space wrap size={8}>
        <Tag color="purple">{CANDIDATE_KIND_LABELS[candidate.kind]}</Tag>
        <Typography.Text strong>
          {candidate.entity_a.name} ↔ {candidate.entity_b.name}
        </Typography.Text>
        <StatusTag status={candidate.status} />
        <Tag color="blue">置信度 {formatConfidence(candidate.confidence)}</Tag>
      </Space>
      <Space wrap size={4}>
        {candidate.evidence.map((item, index) => (
          <Tag key={`${item.reason}-${index}`}>{EVIDENCE_REASON_LABELS[item.reason] ?? item.reason}</Tag>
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
      setValidationError("请填写复核意见");
      return;
    }
    setValidationError(null);
    mutation.mutate({ decision, reason: trimmed });
  };

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Space wrap size={8}>
        <Tag color="purple">{CANDIDATE_KIND_LABELS[candidate.kind]}</Tag>
        <StatusTag status={candidate.status} />
        <Tag color="blue">置信度 {formatConfidence(candidate.confidence)}</Tag>
      </Space>

      <Card size="small" title="候选实体">
        <Space direction="vertical" size={4}>
          <Typography.Text>
            A：{candidate.entity_a.name}（{candidate.entity_a.kind}）
          </Typography.Text>
          <Typography.Text>
            B：{candidate.entity_b.name}（{candidate.entity_b.kind}）
          </Typography.Text>
        </Space>
      </Card>

      <Card size="small" title="候选依据">
        {candidate.evidence.length === 0 ? (
          <Typography.Text type="secondary">没有候选依据</Typography.Text>
        ) : (
          <List
            size="small"
            dataSource={candidate.evidence}
            renderItem={(item, index) => (
              <List.Item key={`${item.reason}-${index}`}>
                <Space direction="vertical" size={2}>
                  <Tag>{EVIDENCE_REASON_LABELS[item.reason] ?? item.reason}</Tag>
                  {item.detail ? <Typography.Text>{item.detail}</Typography.Text> : null}
                  {item.fact_id ? (
                    <Typography.Text type="secondary">事实 {item.fact_id}</Typography.Text>
                  ) : null}
                </Space>
              </List.Item>
            )}
          />
        )}
      </Card>

      <Card size="small" title="提交复核">
        <form onSubmit={submit}>
          <Space direction="vertical" size="small" style={{ width: "100%" }}>
            <Radio.Group
              value={decision}
              onChange={(event) => setDecision(event.target.value as CandidateDecision)}
              options={CANDIDATE_DECISIONS}
            />

            <Input.TextArea
              data-testid="candidate-review-reason"
              rows={3}
              value={reason}
              placeholder="复核意见（必填）"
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
                  message={RULES_RERUNNING_MESSAGE}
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
                message={`复核已提交；核查提示新增 ${mutation.data.flags_created} 条，撤销 ${mutation.data.flags_retired} 条`}
              />
            ) : null}

            <Space>
              <Button
                type="primary"
                htmlType="submit"
                data-testid="candidate-review-submit"
                loading={mutation.isPending}
              >
                提交复核
              </Button>
              <Button onClick={onClose} data-testid="candidate-review-close">
                关闭
              </Button>
            </Space>
          </Space>
        </form>
      </Card>
    </Space>
  );
}
