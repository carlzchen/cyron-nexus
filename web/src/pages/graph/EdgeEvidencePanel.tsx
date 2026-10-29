import { Alert, Button, Card, Descriptions, Empty, Skeleton, Space, Tag, Typography, theme } from "antd";
import type { Schemas } from "@/api/client";
import { ProblemAlert } from "@/components";
import { useI18n } from "@/i18n";
import {
  factKindLabel,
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
  const { t } = useI18n();
  const { token } = theme.useToken();
  return (
    <Card
      data-testid="edge-evidence-panel"
      size="small"
      title={t("graph.edge_evidence")}
      style={{ width: 420 }}
      extra={
        <Button size="small" type="link" onClick={onClose} data-testid="edge-evidence-close">
          {t("graph.close")}
        </Button>
      }
    >
      <Descriptions size="small" column={1} bordered>
        <Descriptions.Item label={t("graph.field_relation")}>
          {relTypeLabel(edge.rel_type, t)}
        </Descriptions.Item>
        <Descriptions.Item label={t("graph.field_pair")}>
          {srcName} → {dstName}
        </Descriptions.Item>
        <Descriptions.Item label={t("graph.field_strength")}>
          {edge.strength === "weak" ? (
            <Tag color="orange" data-testid="edge-strength">
              {t("graph.strength_weak")}
            </Tag>
          ) : (
            <Tag color="blue" data-testid="edge-strength">
              {t("graph.strength_strong")}
            </Tag>
          )}
        </Descriptions.Item>
        <Descriptions.Item label={t("graph.field_source")}>{edge.provider}</Descriptions.Item>
        {edge.as_of ? (
          <Descriptions.Item label={t("graph.field_as_of")}>{edge.as_of}</Descriptions.Item>
        ) : null}
      </Descriptions>

      <Typography.Title level={5} style={{ marginTop: 16 }}>
        {t("graph.facts")}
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
                style={{ borderTop: `1px solid ${token.colorBorderSecondary}`, paddingTop: 8, marginTop: 8 }}
              >
                <Space size={4} wrap>
                  <Tag color="geekblue">{factKindLabel(fact.kind, t)}</Tag>
                  <Tag color={verifyStatusColor(fact.verify_status)}>
                    {verifyStatusLabel(fact.verify_status, t)}
                  </Tag>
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
                  <Typography.Text data-testid="fact-pages">
                    {formatPageRange(fact.quote, t)}
                  </Typography.Text>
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
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t("graph.no_facts")} />
        )
      ) : null}

      {!loading && evidence && evidence.registry.length > 0 ? (
        <>
          <Typography.Title level={5} style={{ marginTop: 16 }}>
            {t("graph.registry")}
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
          message={t("graph.no_evidence_title")}
          description={t("graph.no_evidence_desc")}
        />
      ) : null}
    </Card>
  );
}

export default EdgeEvidencePanel;
