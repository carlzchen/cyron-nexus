/**
 * Issuer-centred view of a subgraph: first-hop neighbours are grouped by role (shareholders,
 * officers, customers, ...); large groups collapse into one cluster node until expanded. Second-hop
 * entities are only shown when they bridge two visible neighbours — the paths a reviewer cares about.
 */
import type { ElementDefinition } from "cytoscape";
import type { Schemas } from "@/api/client";

type Node = Schemas["GraphNode"];
type Edge = Schemas["GraphEdge"];

export const CLUSTER_MIN = 7;
export const MAX_BRIDGES = 12;
const OFFICER = new Set(["DIRECTOR_OF", "SUPERVISOR_OF", "EXECUTIVE_OF", "LEGAL_REP_OF"]);

/** Role of `other` relative to the issuer, from one issuer edge. */
export function roleOf(edge: Edge, issuer: string): string {
  const inbound = edge.dst === issuer;
  if (edge.rel_type === "HOLDS" || edge.rel_type === "CONTROLS") return inbound ? "股东" : "子公司及对外投资";
  if (OFFICER.has(edge.rel_type)) return "董监高";
  if (edge.rel_type === "CUSTOMER_OF") return "客户";
  if (edge.rel_type === "SUPPLIER_OF") return "供应商";
  if (edge.rel_type === "ACTS_IN_CONCERT" || edge.rel_type === "VOTING_PROXY") return "一致行动";
  if (edge.rel_type.startsWith("SAME_") || edge.rel_type.startsWith("POSSIBLY_")) return "疑似同一主体";
  return "其他关联";
}
const PRIORITY = ["既是客户又是供应商", "一致行动", "股东", "董监高", "子公司及对外投资", "客户", "供应商", "疑似同一主体", "其他关联"];

export interface FocusView {
  elements: ElementDefinition[];
  groups: { role: string; size: number; collapsed: boolean }[];
  hidden: number;
  alerts: number;
}

const norm = (name: string) => name.replace(/首次公开发行.*$/, "").replace(/[\s()（）·•]/g, "");

export function focusElements(raw: Schemas["Subgraph"], expanded: Set<string>, showAll: boolean): FocusView {
  const first = raw.nodes.find((n) => n.is_issuer) ?? raw.nodes[0];
  // Entities that are the issuer under another name (offering title, short name) collapse into it.
  const same = new Set(raw.nodes.filter((n) => first && n.id !== first.id && norm(n.name) === norm(first.name)).map((n) => n.id));
  const canon = (id: string) => (same.has(id) && first ? first.id : id);
  const issuerNode = first && { ...first, name: first.name.replace(/首次公开发行.*$/, "") };
  const sub = {
    ...raw,
    nodes: raw.nodes.filter((n) => !same.has(n.id)).map((n) => (n.id === first?.id && issuerNode ? issuerNode : n)),
    edges: raw.edges.map((e) => ({ ...e, src: canon(e.src), dst: canon(e.dst) })).filter((e) => e.src !== e.dst),
  };
  const byId = new Map(sub.nodes.map((n) => [n.id, n]));
  const issuer = first?.id;
  const roles = new Map<string, Set<string>>();
  for (const e of sub.edges) {
    const other = e.src === issuer ? e.dst : e.dst === issuer ? e.src : null;
    if (!other || other === issuer) continue;
    if (!roles.has(other)) roles.set(other, new Set());
    roles.get(other)!.add(roleOf(e, issuer));
  }
  // One role per neighbour; a party on both sides of trade is the headline alert.
  const roleFor = new Map<string, string>();
  for (const [id, set] of roles) {
    if (set.has("客户") && set.has("供应商")) roleFor.set(id, "既是客户又是供应商");
    else roleFor.set(id, PRIORITY.find((r) => set.has(r)) ?? "其他关联");
  }
  const members = new Map<string, string[]>();
  for (const [id, role] of roleFor) members.set(role, [...(members.get(role) ?? []), id]);

  const visible = new Set<string>(issuer ? [issuer] : []);
  const cluster = new Map<string, string>(); // member id -> cluster node id
  const elements: ElementDefinition[] = [];
  const groups: FocusView["groups"] = [];
  const node = (n: Node, level: number, extra: string[] = []) => {
    visible.add(n.id);
    elements.push({ group: "nodes", data: { id: n.id, label: n.name, level }, classes: [`kind-${n.kind}`, ...(n.is_issuer ? ["issuer"] : []), ...extra].join(" ") });
  };
  if (issuer && byId.has(issuer)) node(byId.get(issuer)!, 3);

  for (const role of PRIORITY) {
    const ids = members.get(role) ?? [];
    if (!ids.length) continue;
    const alert = role === "既是客户又是供应商";
    const collapsed = !alert && !showAll && !expanded.has(role) && ids.length >= CLUSTER_MIN;
    groups.push({ role, size: ids.length, collapsed });
    if (collapsed) {
      const cid = `cluster:${role}`;
      elements.push({ group: "nodes", data: { id: cid, label: `${role}  ${ids.length}`, level: 2, role }, classes: "cluster" });
      elements.push({ group: "edges", data: { id: `${cid}:e`, source: cid, target: issuer }, classes: "cluster-edge" });
      for (const id of ids) cluster.set(id, cid);
    } else {
      for (const id of ids) if (byId.has(id)) node(byId.get(id)!, 2, alert ? ["alert"] : []);
    }
  }

  // Second hop: keep entities linking two different visible neighbours (or everything if showAll).
  let hidden = 0;
  const links = new Map<string, Set<string>>();
  for (const e of sub.edges) {
    for (const [a, b] of [[e.src, e.dst], [e.dst, e.src]] as const) {
      if (roleFor.has(a) || a === issuer) continue;
      if (visible.has(b) || cluster.has(b)) {
        if (!links.has(a)) links.set(a, new Set());
        links.get(a)!.add(cluster.get(b) ?? b);
      }
    }
  }
  // Strongest bridges first; a ring of hundreds of them is unreadable, so cap the default view.
  const ranked = [...links].filter(([id]) => byId.has(id)).sort((a, b) => b[1].size - a[1].size);
  let bridges = 0;
  for (const [id, via] of ranked) {
    if (showAll || (via.size >= 2 && bridges < MAX_BRIDGES)) {
      node(byId.get(id)!, 1, via.size >= 2 ? ["bridge"] : []);
      if (via.size >= 2) bridges += 1;
    } else hidden += 1;
  }
  hidden += sub.nodes.filter((n) => !visible.has(n.id) && !cluster.has(n.id) && !links.has(n.id)).length;

  const seen = new Set<string>();
  for (const e of sub.edges) {
    const s = visible.has(e.src) ? e.src : cluster.get(e.src);
    const d = visible.has(e.dst) ? e.dst : cluster.get(e.dst);
    if (!s || !d || s === d) continue;
    const viaCluster = s !== e.src || d !== e.dst;
    const key = `${s}>${d}>${e.rel_type}`;
    // Cluster spokes are drawn once; other edges into a collapsed group only add noise until it opens.
    if (viaCluster && (s === issuer || d === issuer || !showAll)) continue;
    if (seen.has(key)) continue;
    seen.add(key);
    elements.push({
      group: "edges",
      data: { id: viaCluster ? `agg:${key}` : e.edge_key, source: s, target: d, relType: e.rel_type, edgeKey: viaCluster ? "" : e.edge_key },
      classes: [e.strength === "weak" ? "weak" : "", viaCluster ? "agg" : ""].join(" ").trim(),
    });
  }
  return { elements, groups, hidden, alerts: (members.get("既是客户又是供应商") ?? []).length };
}
