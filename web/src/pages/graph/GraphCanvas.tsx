import { useEffect, useRef } from "react";
import cytoscape from "cytoscape";
import type { Core, EventObjectEdge } from "cytoscape";
import { theme } from "antd";
import type { Schemas } from "@/api/client";
import { useI18n } from "@/i18n";
import { toElements } from "./elements";

const STYLES: NonNullable<cytoscape.CytoscapeOptions["style"]> = [
  {
    selector: "node",
    style: {
      label: "data(label)",
      "font-size": "11px",
      "text-wrap": "wrap",
      "text-max-width": "110px",
      "background-color": "#d9d9d9",
      "border-width": "1px",
      "border-color": "#8c8c8c",
      width: "34px",
      height: "34px",
    },
  },
  {
    selector: "node.issuer",
    style: {
      "background-color": "#1677ff",
      "border-color": "#0958d9",
      width: "48px",
      height: "48px",
      shape: "round-rectangle",
      color: "#0958d9",
      "font-weight": "bold",
    },
  },
  {
    selector: "node.kind-person",
    style: { shape: "ellipse", "background-color": "#b7eb8f", "border-color": "#52c41a" },
  },
  {
    selector: "node.private",
    style: { "border-style": "dashed", "border-width": "2px" },
  },
  {
    selector: "edge",
    style: {
      width: "2px",
      label: "data(label)",
      "font-size": "9px",
      "text-background-color": "#ffffff",
      "text-background-opacity": 0.85,
      "text-background-padding": "2px",
      "curve-style": "bezier",
      "target-arrow-shape": "triangle",
      "line-color": "#8c8c8c",
      "target-arrow-color": "#8c8c8c",
    },
  },
  {
    selector: "edge.weak",
    style: {
      "line-style": "dashed",
      "line-color": "#faad14",
      "target-arrow-color": "#faad14",
    },
  },
];

export interface GraphCanvasProps {
  subgraph: Schemas["Subgraph"];
  onEdgeSelect: (edgeKey: string) => void;
}

/** Cytoscape canvas; taps on an edge bubble up as an edge key selection. */
export function GraphCanvas({ subgraph, onEdgeSelect }: GraphCanvasProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const cyRef = useRef<Core | null>(null);
  const { token } = theme.useToken();
  const { t } = useI18n();

  useEffect(() => {
    const container = containerRef.current;
    if (container === null) return;

    const cy = cytoscape({
      container,
      elements: toElements(subgraph, t),
      style: STYLES,
      layout: { name: "cose", animate: false, padding: 28, nodeRepulsion: 8000 },
    });

    // Cytoscape's stylesheet is static, so label colours are applied per theme here. Headless
    // test doubles do not implement the style API; skipping keeps the canvas testable.
    if (typeof cy.style === "function") {
      cy.style()
        .selector("node")
        .style({ color: token.colorText })
        .selector("edge")
        .style({ "text-background-color": token.colorBgContainer, color: token.colorText })
        .update();
    }

    cy.on("tap", "edge", (event: EventObjectEdge) => {
      onEdgeSelect(event.target.id());
    });

    cyRef.current = cy;
    return () => {
      cy.destroy();
      cyRef.current = null;
    };
  }, [subgraph, onEdgeSelect, t, token.colorText, token.colorBgContainer]);

  return (
    <div
      ref={containerRef}
      data-testid="graph-canvas"
      style={{
        width: "100%",
        height: 520,
        background: token.colorBgContainer,
        border: `1px solid ${token.colorBorderSecondary}`,
        borderRadius: 6,
      }}
    />
  );
}

export default GraphCanvas;
