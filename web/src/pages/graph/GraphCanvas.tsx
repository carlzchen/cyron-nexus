import { useEffect, useMemo, useRef, useState } from "react";
import cytoscape from "cytoscape";
import type { Core, EventObjectEdge, EventObjectNode } from "cytoscape";
import type { Schemas } from "@/api/client";
import { focusElements } from "./focus";
import "./graph.css";

const NAVY = "#0B2545";
const GOLD = "#B08D57";
const RED = "#9b2c2c";

const STYLES: NonNullable<cytoscape.CytoscapeOptions["style"]> = [
  {
    selector: "node",
    style: {
      label: "data(label)", "font-size": "13px", color: "#2b3440", "text-wrap": "ellipsis", "text-max-width": "120px",
      "text-valign": "bottom", "text-margin-y": 4, width: 18, height: 18,
      "background-color": "#f3efe6", "border-width": 1.5, "border-color": "#b9ab8c",
    },
  },
  { selector: "node.kind-person", style: { "background-color": "#e4ecf4", "border-color": "#6f8aa6" } },
  {
    selector: "node.issuer",
    style: {
      shape: "round-rectangle", width: "label", padding: "10px", height: 30, "background-color": NAVY, "border-color": GOLD, "border-width": 2,
      color: "#fff", "text-valign": "center", "text-margin-y": 0, "font-size": "14px", "font-weight": "bold", "text-max-width": "300px",
    },
  },
  {
    selector: "node.cluster",
    style: {
      shape: "round-rectangle", width: "label", height: 24, padding: "8px", "background-color": "#fbf7ee", "border-color": GOLD,
      "border-width": 1.5, "text-valign": "center", "text-margin-y": 0, "font-size": "13px", color: NAVY, "text-max-width": "200px",
    },
  },
  { selector: "node.alert", style: { "border-color": RED, "border-width": 3, "background-color": "#fbeaea", color: RED, "font-weight": "bold" } },
  { selector: "node.bridge", style: { "border-color": "#a16207", "border-width": 2.5, shape: "diamond" } },
  { selector: "node.dim", style: { opacity: 0.15 } },
  {
    selector: "edge",
    style: {
      width: 1.2, "line-color": "#cbc3b0", "curve-style": "bezier", "target-arrow-shape": "triangle", "arrow-scale": 0.7,
      "target-arrow-color": "#cbc3b0",
    },
  },
  { selector: "edge.agg", style: { "line-style": "dotted", width: 1.5 } },
  { selector: "edge.cluster-edge", style: { "line-color": GOLD, "target-arrow-color": GOLD, width: 2 } },
  { selector: "edge.weak", style: { "line-style": "dashed", "line-color": "#d4a017", "target-arrow-color": "#d4a017" } },
  { selector: "edge.hot", style: { "line-color": NAVY, "target-arrow-color": NAVY, width: 2.5 } },
  { selector: "edge.dim", style: { opacity: 0.08 } },
];

export interface GraphCanvasProps {
  subgraph: Schemas["Subgraph"];
  onEdgeSelect?: (edgeKey: string) => void;
  height?: number;
}

/** Issuer-centred, clustered relationship map. Click a cluster to expand it; click an edge for evidence. */
export function GraphCanvas({ subgraph, onEdgeSelect, height = 560 }: GraphCanvasProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const cyRef = useRef<Core | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [showAll, setShowAll] = useState(false);
  const view = useMemo(() => focusElements(subgraph, expanded, showAll), [subgraph, expanded, showAll]);

  useEffect(() => {
    const container = containerRef.current;
    if (container === null) return;
    const cy = cytoscape({
      container,
      elements: view.elements,
      style: STYLES,
      minZoom: 0.2,
      maxZoom: 2.5,
      wheelSensitivity: 0.25,
      // The focused view is small (tens of nodes), so a force layout is instant and compact; fall back
      // to concentric rings only when "show all" puts hundreds of nodes on screen.
      layout: (view.elements.length > 260
        ? { name: "concentric", animate: false, padding: 24, minNodeSpacing: 6, concentric: (n: cytoscape.NodeSingular) => Number(n.data("level") ?? 1), levelWidth: () => 1 }
        : { name: "cose", animate: false, padding: 30, randomize: true, nodeRepulsion: () => 600000, nodeOverlap: 40, idealEdgeLength: () => 110, edgeElasticity: () => 80, gravity: 0.25, numIter: 2500, componentSpacing: 80 }) as cytoscape.LayoutOptions,
    });
    // Small graphs would otherwise be fitted to a huge zoom.
    if (typeof cy.zoom === "function" && cy.zoom() > 1.4) cy.zoom(1.4);
    if (typeof cy.center === "function") cy.center();
    cy.on("tap", "edge", (event: EventObjectEdge) => {
      const key = event.target.data?.("edgeKey") ?? event.target.id();
      if (key && !String(key).startsWith("agg:") && !String(key).startsWith("cluster:")) onEdgeSelect?.(String(key));
    });
    cy.on("tap", "node", (event: EventObjectNode) => {
      const role = event.target.data?.("role");
      if (role) setExpanded((prev) => new Set(prev).add(String(role)));
    });
    // Hover focus: fade everything except the node's neighbourhood.
    cy.on("mouseover", "node", (event: EventObjectNode) => {
      const hood = event.target.closedNeighborhood();
      cy.elements().not(hood).addClass("dim");
      hood.edges().addClass("hot");
    });
    cy.on("mouseout", "node", () => cy.elements().removeClass("dim hot"));
    cyRef.current = cy;
    return () => {
      cy.destroy();
      cyRef.current = null;
    };
  }, [view, onEdgeSelect]);

  const collapsed = view.groups.filter((g) => g.collapsed);
  return (
    <div className="gx">
      <div className="gx-bar">
        <span className="gx-groups">
          {view.groups.map((g) => (
            <button
              type="button"
              key={g.role}
              className={`${g.collapsed ? "" : "on"} ${g.role === "既是客户又是供应商" ? "alert" : ""}`}
              onClick={() => setExpanded((prev) => {
                const next = new Set(prev);
                if (next.has(g.role)) next.delete(g.role); else next.add(g.role);
                return next;
              })}
            >
              {g.role}<b>{g.size}</b>
            </button>
          ))}
        </span>
        <span className="gx-tools">
          {collapsed.length > 0 && !showAll && <button type="button" onClick={() => setExpanded(new Set(view.groups.map((g) => g.role)))}>全部展开</button>}
          <button type="button" onClick={() => setShowAll(!showAll)}>{showAll ? "只看重点" : `显示全部${view.hidden ? `（另 ${view.hidden} 个间接主体）` : ""}`}</button>
          <button type="button" onClick={() => cyRef.current?.fit(undefined, 24)}>适应窗口</button>
        </span>
      </div>
      <div ref={containerRef} data-testid="graph-canvas" className="gx-canvas" style={{ height }} />
      <div className="gx-legend">
        <span><i className="l-issuer" />发行人</span>
        <span><i className="l-alert" />既是客户又是供应商</span>
        <span><i className="l-bridge" />间接关联（连接两个以上直接关联方）</span>
        <span><i className="l-cluster" />分组，点击展开</span>
        <span><i className="l-person" />自然人</span>
      </div>
    </div>
  );
}

export default GraphCanvas;
