import type { ElementDefinition } from "cytoscape";
import type { Schemas } from "@/api/client";
import { translate } from "@/i18n";
import type { MessageKey } from "@/i18n/messages";

/** Message variables supported by the dictionaries. */
export type MessageVars = Record<string, string | number>;

/** Translator signature shared by `useI18n().t` and the plain helpers below. */
export type Translate = (key: MessageKey, vars?: MessageVars) => string;

/** zh-CN translator used by callers outside React (tests, module-level helpers). */
const sourceLanguage: Translate = (key, vars) => translate("zh-CN", key, vars);

/** Message keys for relationship types (contracts/ts/api.d.ts#RelType). */
export const REL_TYPE_KEYS: Record<Schemas["RelType"], MessageKey> = {
  HOLDS: "graph.rel.HOLDS",
  DIRECTOR_OF: "graph.rel.DIRECTOR_OF",
  SUPERVISOR_OF: "graph.rel.SUPERVISOR_OF",
  EXECUTIVE_OF: "graph.rel.EXECUTIVE_OF",
  LEGAL_REP_OF: "graph.rel.LEGAL_REP_OF",
  CUSTOMER_OF: "graph.rel.CUSTOMER_OF",
  SUPPLIER_OF: "graph.rel.SUPPLIER_OF",
  ACTS_IN_CONCERT: "graph.rel.ACTS_IN_CONCERT",
  VOTING_PROXY: "graph.rel.VOTING_PROXY",
  FAMILY_OF: "graph.rel.FAMILY_OF",
  CONTROLS: "graph.rel.CONTROLS",
  SAME_ADDRESS: "graph.rel.SAME_ADDRESS",
  SAME_CONTACT: "graph.rel.SAME_CONTACT",
  POSSIBLY_SAME_PERSON: "graph.rel.POSSIBLY_SAME_PERSON",
  POSSIBLY_SAME_COMPANY: "graph.rel.POSSIBLY_SAME_COMPANY",
  SAME_PERSON: "graph.rel.SAME_PERSON",
  SAME_COMPANY: "graph.rel.SAME_COMPANY",
};

/** Message keys for fact kinds (contracts/ts/api.d.ts#FactKind). */
export const FACT_KIND_KEYS: Record<Schemas["FactKind"], MessageKey> = {
  shareholder: "graph.fact_kind.shareholder",
  officer: "graph.fact_kind.officer",
  subsidiary: "graph.fact_kind.subsidiary",
  disclosed_related_party: "graph.fact_kind.disclosed_related_party",
  top_customer: "graph.fact_kind.top_customer",
  top_supplier: "graph.fact_kind.top_supplier",
  related_transaction: "graph.fact_kind.related_transaction",
  concert_party: "graph.fact_kind.concert_party",
  voting_proxy: "graph.fact_kind.voting_proxy",
  trust_or_platform: "graph.fact_kind.trust_or_platform",
  cornerstone_investor: "graph.fact_kind.cornerstone_investor",
  inquiry_verification: "graph.fact_kind.inquiry_verification",
  alias: "graph.fact_kind.alias",
  contract_term: "graph.fact_kind.contract_term",
  visit_record: "graph.fact_kind.visit_record",
  confirmation: "graph.fact_kind.confirmation",
  connected_transaction: "graph.fact_kind.connected_transaction",
  control_arrangement: "graph.fact_kind.control_arrangement",
  underwriter: "graph.fact_kind.underwriter",
};

const VERIFY_KEYS: Record<Schemas["VerifyStatus"], MessageKey> = {
  verified: "graph.verify.verified",
  verified_fuzzy: "graph.verify.verified_fuzzy",
  unverified: "graph.verify.unverified",
};

const VERIFY_COLORS: Record<Schemas["VerifyStatus"], string> = {
  verified: "green",
  verified_fuzzy: "orange",
  unverified: "red",
};

/** Translate a relationship type; falls back to the raw contract value. */
export function relTypeLabel(relType: Schemas["RelType"], t: Translate = sourceLanguage): string {
  const key = REL_TYPE_KEYS[relType];
  return key ? t(key) : relType;
}

/** Translate a fact kind; falls back to the raw contract value. */
export function factKindLabel(kind: Schemas["FactKind"], t: Translate = sourceLanguage): string {
  const key = FACT_KIND_KEYS[kind];
  return key ? t(key) : kind;
}

/** Translate a quote verification status; falls back to the raw contract value. */
export function verifyStatusLabel(
  status: Schemas["VerifyStatus"],
  t: Translate = sourceLanguage,
): string {
  const key = VERIFY_KEYS[status];
  return key ? t(key) : status;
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
 * Edge labels are translated here, so the canvas follows the display language.
 */
export function toElements(
  subgraph: Schemas["Subgraph"],
  t: Translate = sourceLanguage,
): ElementDefinition[] {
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
      label: relTypeLabel(edge.rel_type, t),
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
export function formatPageRange(quote: Schemas["Quote"], t: Translate = sourceLanguage): string {
  const pages =
    quote.page_start === quote.page_end
      ? t("graph.page_one", { page: quote.page_start })
      : t("graph.page_range", { start: quote.page_start, end: quote.page_end });
  return quote.printed_page
    ? `${pages}${t("graph.printed_page", { printed: quote.printed_page })}`
    : pages;
}
