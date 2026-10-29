import { useCallback, useMemo, useState } from "react";
import { Alert, Button, Card, Empty, Skeleton, Space, Tag, Typography } from "antd";
import { useQuery } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { DegradeBadge, ProblemAlert } from "@/components";
import { useI18n } from "@/i18n";
import { EdgeEvidencePanel } from "./EdgeEvidencePanel";
import { GraphCanvas } from "./GraphCanvas";
import { relTypeLabel } from "./elements";

/**
 * Project relationship graph.
 *
 * Data comes from GET /projects/{id}/graph (Cytoscape converts it through
 * toElements) and edge evidence from GET /projects/{id}/graph/edges/{key}.
 * Weak edges are dashed on the canvas; selecting one opens the evidence panel.
 */
export default function GraphPage() {
  const { t } = useI18n();
  const { id } = useParams<{ id: string }>();
  const projectId = id ?? "";
  const [selectedEdgeKey, setSelectedEdgeKey] = useState<string | null>(null);

  const graphQuery = useQuery({
    queryKey: ["project-graph", projectId],
    queryFn: async (): Promise<Schemas["Subgraph"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/graph", {
          params: {
            path: { project_id: projectId },
            query: { depth: 2, include_weak: true },
          },
        }),
      ),
    enabled: projectId.length > 0,
  });

  const evidenceQuery = useQuery({
    queryKey: ["edge-evidence", projectId, selectedEdgeKey],
    queryFn: async (): Promise<Schemas["EdgeEvidence"]> => {
      if (selectedEdgeKey === null) throw new Error("no edge selected");
      return unwrap(
        await api.GET("/projects/{project_id}/graph/edges/{edge_key}", {
          params: { path: { project_id: projectId, edge_key: selectedEdgeKey } },
        }),
      );
    },
    enabled: projectId.length > 0 && selectedEdgeKey !== null,
  });

  const handleEdgeSelect = useCallback((edgeKey: string) => {
    setSelectedEdgeKey(edgeKey);
  }, []);

  const handleEvidenceClose = useCallback(() => {
    setSelectedEdgeKey(null);
  }, []);

  const subgraph = graphQuery.data;

  const nodeNames = useMemo(() => {
    const names = new Map<string, string>();
    for (const node of subgraph?.nodes ?? []) names.set(node.id, node.name);
    return names;
  }, [subgraph]);

  const selectedEdge = useMemo(
    () => subgraph?.edges.find((edge) => edge.edge_key === selectedEdgeKey) ?? null,
    [subgraph, selectedEdgeKey],
  );

  if (projectId.length === 0) {
    return <Alert type="error" showIcon message={t("graph.missing_project_id")} />;
  }

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Space align="center" wrap>
        <Typography.Title level={4} style={{ margin: 0 }}>
          {t("graph.title")}
        </Typography.Title>
        {subgraph ? (
          <>
            <Tag data-testid="graph-backend">{subgraph.backend}</Tag>
            <Typography.Text type="secondary" data-testid="graph-counts">
              {t("graph.counts", {
                entities: subgraph.nodes.length,
                relations: subgraph.edges.length,
              })}
            </Typography.Text>
          </>
        ) : null}
        <Button size="small" onClick={() => void graphQuery.refetch()} data-testid="graph-refresh">
          {t("graph.refresh")}
        </Button>
      </Space>

      {graphQuery.isLoading ? (
        <div data-testid="graph-loading">
          <Skeleton active paragraph={{ rows: 8 }} />
        </div>
      ) : null}

      {graphQuery.isError ? <ProblemAlert error={graphQuery.error} /> : null}

      {subgraph?.truncated ? (
        <Alert
          data-testid="graph-truncated"
          type="warning"
          showIcon
          message={t("graph.truncated_title")}
          description={t("graph.truncated_desc")}
        />
      ) : null}

      {subgraph?.backend === "pg_snapshot" ? (
        <div data-testid="graph-degrade">
          <DegradeBadge level={3} reasons={[t("graph.degrade_reason")]} />
        </div>
      ) : null}

      {subgraph && subgraph.nodes.length === 0 ? (
        <Card>
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t("graph.empty")} />
        </Card>
      ) : null}

      {subgraph && subgraph.nodes.length > 0 ? (
        <div style={{ display: "flex", gap: 16, alignItems: "flex-start" }}>
          <div style={{ flex: "1 1 auto", minWidth: 0 }}>
            <GraphCanvas subgraph={subgraph} onEdgeSelect={handleEdgeSelect} />
            <Card
              size="small"
              title={t("graph.edge_list")}
              style={{ marginTop: 12 }}
              data-testid="graph-edge-list"
            >
              <Space direction="vertical" size={4} style={{ width: "100%", maxHeight: 240, overflowY: "auto" }}>
                {subgraph.edges.map((edge) => (
                  <Button
                    key={edge.edge_key}
                    block
                    size="small"
                    type={edge.edge_key === selectedEdgeKey ? "primary" : "default"}
                    style={{ textAlign: "left" }}
                    data-testid="graph-edge-item"
                    onClick={() => handleEdgeSelect(edge.edge_key)}
                  >
                    {nodeNames.get(edge.src) ?? edge.src} —{relTypeLabel(edge.rel_type, t)}→{" "}
                    {nodeNames.get(edge.dst) ?? edge.dst}
                    {edge.strength === "weak" ? t("graph.weak_suffix") : ""}
                  </Button>
                ))}
              </Space>
            </Card>
          </div>

          {selectedEdge ? (
            <EdgeEvidencePanel
              edge={selectedEdge}
              srcName={nodeNames.get(selectedEdge.src) ?? selectedEdge.src}
              dstName={nodeNames.get(selectedEdge.dst) ?? selectedEdge.dst}
              evidence={evidenceQuery.data}
              loading={evidenceQuery.isLoading}
              error={evidenceQuery.isError ? evidenceQuery.error : undefined}
              onClose={handleEvidenceClose}
            />
          ) : (
            <Card size="small" style={{ width: 420 }} data-testid="graph-hint">
              <Typography.Text type="secondary">{t("graph.hint")}</Typography.Text>
            </Card>
          )}
        </div>
      ) : null}
    </Space>
  );
}

export { toElements, formatPageRange, relTypeLabel } from "./elements";
