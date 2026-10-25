import { Alert, Button, Card, Descriptions, Empty, Skeleton, Space, Tag, Typography } from "antd";
import type { Schemas } from "@/api/client";
import { ProblemAlert } from "@/components";
import {
  FACT_KIND_LABELS,
  formatPageRange,
  relTypeLabel,
  verifyStatusColor,
  verifyStatusLabel,
} from "./elements";

export interface EdgeEvidencePanelProps {
  edge: Schemas["GraphEdge"];
  srcName: string;
  dstName: string;
  evidence?: Schemas["EdgeEvidence"];
  loading: boolean;
  error?: unknown;
  onClose: () => void;
}

/** Right-hand panel: the facts and page references behind the clicked edge. */
export function EdgeEvidencePanel({
  edge,
  srcName,
  dstName,
  evidence,
  loading,
  error,
  onClose,
}: EdgeEvidencePanelProps) {
  return (
    <Card
      data-testid="edge-evidence-panel"
      size="small"
      title="边证据"
      style={{ width: 420 }}
      extra={
        <Button size="small" type="link" onClick={onClose} data-testid="edge-evidence-close">
          关闭
        </Button>
      }
    >
      <Descriptions size="small" column={1} bordered>
        <Descriptions.Item label="关系">{relTypeLabel(edge.rel_type)}</Descriptions.Item>
        <Descriptions.Item label="两端">
          {srcName} → {dstName}
        </Descriptions.Item>
        <Descriptions.Item label="强度">
          {edge.strength === "weak" ? (
            <Tag color="orange" data-testid="edge-strength">
              弱关系
            </Tag>
          ) : (
            <Tag color="blue" data-testid="edge-strength">
              强关系
            </Tag>
          )}
        </Descriptions.Item>
        <Descriptions.Item label="来源">{edge.provider}</Descriptions.Item>
        {edge.as_of ? <Descriptions.Item label="截至">{edge.as_of}</Descriptions.Item> : null}
      </Descriptions>

      <Typography.Title level={5} style={{ marginTop: 16 }}>
        事实引用
      </Typography.Title>

      {loading ? <Skeleton active paragraph={{ rows: 4 }} data-testid="edge-evidence-loading" /> : null}
      {error !== undefined && error !== null ? <ProblemAlert error={error} /> : null}

      {!loading && error === undefined && evidence ? (
        evidence.facts.length > 0 ? (
          <div data-testid="evidence-facts">
            {evidence.facts.map((fact) => (
              <div
                key={fact.id}
                data-testid="evidence-fact"
                style={{ borderTop: "1px solid #f0f0f0", paddingTop: 8, marginTop: 8 }}
              >
                <Space size={4} wrap>
                  <Tag color="geekblue">{FACT_KIND_LABELS[fact.kind] ?? fact.kind}</Tag>
                  <Tag color={verifyStatusColor(fact.verify_status)}>{verifyStatusLabel(fact.verify_status)}</Tag>
                  <Typography.Text type="secondary" data-testid="fact-id">
                    {fact.id}
                  </Typography.Text>
                </Space>
                <blockquote
                  data-testid="fact-quote"
                  style={{ margin: "8px 0 4px", paddingLeft: 10, borderLeft: "3px solid #d9d9d9" }}
                >
                  {fact.quote.text}
                </blockquote>
                <Space size={8} wrap>
                  <Typography.Text data-testid="fact-pages">{formatPageRange(fact.quote)}</Typography.Text>
                  {fact.quote.document_title ? (
                    <Typography.Text type="secondary" data-testid="fact-document">
                      {fact.quote.document_title}
                    </Typography.Text>
                  ) : null}
                </Space>
              </div>
            ))}
          </div>
        ) : (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该边暂无事实引用" />
        )
      ) : null}

      {!loading && evidence && evidence.registry.length > 0 ? (
        <>
          <Typography.Title level={5} style={{ marginTop: 16 }}>
            工商来源
          </Typography.Title>
          <ul data-testid="evidence-registry" style={{ margin: 0, paddingLeft: 18 }}>
            {evidence.registry.map((item, index) => (
              <li key={`${item.provider}-${item.fact_kind}-${index}`} data-testid="registry-item">
                <Tag>{item.provider}</Tag>
                <Typography.Text>{item.fact_kind}</Typography.Text>
                <Typography.Text type="secondary"> · {item.queried_at}</Typography.Text>
              </li>
            ))}
          </ul>
        </>
      ) : null}

      {!loading && error === undefined && evidence?.facts.length === 0 && evidence.registry.length === 0 ? (
        <Alert
          style={{ marginTop: 12 }}
          type="info"
          showIcon
          message="没有可展示的证据"
          description="该边可能来自工商快照或规则推导，M1 暂无事实引用。"
        />
      ) : null}
    </Card>
  );
}

export default EdgeEvidencePanel;
