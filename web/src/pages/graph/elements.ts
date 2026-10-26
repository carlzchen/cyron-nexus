import type { ElementDefinition } from "cytoscape";
import type { Schemas } from "@/api/client";

/** Chinese labels for relationship types (contracts/ts/api.d.ts#RelType). */
export const REL_TYPE_LABELS: Record<Schemas["RelType"], string> = {
  HOLDS: "持股",
  DIRECTOR_OF: "董事",
  SUPERVISOR_OF: "监事",
  EXECUTIVE_OF: "高管",
  LEGAL_REP_OF: "法定代表人",
  CUSTOMER_OF: "客户",
  SUPPLIER_OF: "供应商",
  ACTS_IN_CONCERT: "一致行动",
  VOTING_PROXY: "表决权委托",
  FAMILY_OF: "亲属",
  CONTROLS: "控制",
  SAME_ADDRESS: "同地址",
  SAME_CONTACT: "同联系方式",
  POSSIBLY_SAME_PERSON: "疑似同一人",
  POSSIBLY_SAME_COMPANY: "疑似同一公司",
  SAME_PERSON: "同一人",
  SAME_COMPANY: "同一公司",
};

export const FACT_KIND_LABELS: Record<Schemas["FactKind"], string> = {
  shareholder: "股东",
  officer: "董监高",
  subsidiary: "子公司",
  disclosed_related_party: "已披露关联方",
  top_customer: "前五大客户",
  top_supplier: "前五大供应商",
  related_transaction: "关联交易",
  concert_party: "一致行动人",
  voting_proxy: "表决权委托",
  trust_or_platform: "信托/资管",
  cornerstone_investor: "基石投资者",
  inquiry_verification: "问询回复核实",
  alias: "别名",
  contract_term: "合同条款",
  visit_record: "走访记录",
  confirmation: "函证",
  connected_transaction: "港股关连交易",
  control_arrangement: "控制安排",
  underwriter: "承销团",
};

const VERIFY_LABELS: Record<Schemas["VerifyStatus"], string> = {
  verified: "已核实",
  verified_fuzzy: "模糊核实",
  unverified: "未核实",
};

const VERIFY_COLORS: Record<Schemas["VerifyStatus"], string> = {
  verified: "green",
  verified_fuzzy: "orange",
  unverified: "red",
};

export function relTypeLabel(relType: Schemas["RelType"]): string {
  return REL_TYPE_LABELS[relType] ?? relType;
}

export function verifyStatusLabel(status: Schemas["VerifyStatus"]): string {
  return VERIFY_LABELS[status] ?? status;
}

export function verifyStatusColor(status: Schemas["VerifyStatus"]): string {
  return VERIFY_COLORS[status] ?? "default";
}

function nodeClasses(node: Schemas["GraphNode"]): string[] {
  const classes = [`kind-${node.kind}`];
  if (node.is_issuer) classes.push("issuer");
  if (node.is_private) classes.push("private");
  return classes;
}

function edgeClasses(edge: Schemas["GraphEdge"]): string[] {
  const classes = [`rel-${edge.rel_type}`];
  if (edge.strength === "weak") classes.push("weak");
  return classes;
}

/**
 * Convert a contract Subgraph into Cytoscape elements.
 *
 * Weak edges get the `weak` class (dashed in the stylesheet) and issuer nodes
 * get the `issuer` class. Private nodes are additionally marked `private`.
 */
export function toElements(subgraph: Schemas["Subgraph"]): ElementDefinition[] {
  const nodes: ElementDefinition[] = subgraph.nodes.map((node) => ({
    group: "nodes",
    data: {
      id: node.id,
      label: node.name,
      kind: node.kind,
      isIssuer: node.is_issuer,
      isPrivate: node.is_private,
      uscc: node.uscc ?? "",
    },
    classes: nodeClasses(node),
  }));

  const edges: ElementDefinition[] = subgraph.edges.map((edge) => ({
    group: "edges",
    data: {
      id: edge.edge_key,
      source: edge.src,
      target: edge.dst,
      label: relTypeLabel(edge.rel_type),
      relType: edge.rel_type,
      provider: edge.provider,
      strength: edge.strength,
      asOf: edge.as_of ?? "",
    },
    classes: edgeClasses(edge),
  }));

  return [...nodes, ...edges];
}

/** Human readable page range for a quote, including the printed page when known. */
export function formatPageRange(quote: Schemas["Quote"]): string {
  const pages =
    quote.page_start === quote.page_end
      ? `第 ${quote.page_start} 页`
      : `第 ${quote.page_start}–${quote.page_end} 页`;
  return quote.printed_page ? `${pages}（印刷页 ${quote.printed_page}）` : pages;
}
