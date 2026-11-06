/** Turns raw project data (flags, facts, documents) into a conclusion-first brief. Pure functions. */
import type { Schemas } from "@/api/client";

type Flag = Schemas["Flag"];
type Fact = Schemas["Fact"];
type Doc = Schemas["ProjectDocument"];
type Quote = Schemas["Quote"];

export interface Evidence { documentId: string; document: string; page: number; text: string }
export interface Row { [key: string]: string }
export interface Finding {
  ruleId: string;
  severity: "high" | "medium" | "low" | "info";
  title: string;
  subject: string;
  why: string;
  action: string;
  rows: Row[];
  evidence: Evidence[];
}
export interface Gap { ruleId: string; title: string; need: string }
export interface Brief {
  company: string;
  findings: Finding[];
  notices: Finding[];
  ignored: string[];
  gaps: Gap[];
  shareholders: Row[];
  customers: Row[];
  suppliers: Row[];
  related: Row[];
  officers: Row[];
  subsidiaries: Row[];
  transactions: Row[];
  documents: { title: string; pages: number; status: string }[];
  stats: { documents: number; pages: number; facts: number; rules: number };
}

const PLACEHOLDER = /^(客户|供应商|公司)\s*[A-Z一二三四五六七八九十甲乙丙丁]$/;

/** Drop disclosure suffixes ("，系发行人股东") and offering titles; unify interpuncts. */
export function cleanName(name: string | null | undefined): string {
  return (name ?? "")
    .replace(/[，,]\s*(系|为|是).*$/, "")
    .replace(/首次公开发行.*$/, "")
    .replace(/[•‧∙]/g, "·")
    .trim();
}
const keyOf = (name: string) => cleanName(name).replace(/[\s()（）·]/g, "");

function raw(v: unknown): string {
  if (v && typeof v === "object") {
    const o = v as { raw_text?: string; value?: string; unit_text?: string };
    const text = o.raw_text ?? o.value ?? "";
    return o.unit_text && !text.includes(o.unit_text) ? `${text} ${o.unit_text}` : text;
  }
  return v == null ? "" : String(v);
}
const pct = (v: unknown) => raw(v).replace(/^发行人持股/, "");
const p = (f: Fact) => (f.payload ?? {}) as Record<string, unknown>;

/** "…首次公开发行股票并在科创板上市招股说明书" -> "招股说明书"; "…关于…的回复" -> the short tail. */
export function shortDoc(title: string): string {
  const m = title.match(/(招股说明书|招股意向书|法律意见书|律师工作报告|审计报告|保荐书|问询函的回复|意见落实函的回复|审议会议.*公告)/);
  return m ? m[1] : title.slice(-16);
}

export function evidenceOf(q: Quote | null | undefined): Evidence | null {
  if (!q?.document_id || !q.text) return null;
  return { documentId: q.document_id, document: q.document_title ?? "", page: q.page_start ?? 1, text: q.text };
}
function uniqEvidence(list: (Evidence | null)[], max = 4): Evidence[] {
  const seen = new Set<string>();
  const out: Evidence[] = [];
  for (const e of list) {
    if (!e) continue;
    const k = `${e.documentId}:${e.page}`;
    if (seen.has(k)) continue;
    seen.add(k);
    out.push(e);
    if (out.length >= max) break;
  }
  return out;
}

const NEED: Record<string, string> = {
  "registry:basic": "交易对手的工商登记信息（成立日期、注册资本、股东）",
  "registry:change_record": "交易对手的工商变更记录",
  counterparty_side_data: "主要客户、供应商的股东及董监高名单",
};

const byYearRank = (a: Row, b: Row) => (b.year ?? "").localeCompare(a.year ?? "") || Number(a.rank) - Number(b.rank);

export function buildBrief(input: { project: Schemas["Project"]; flags: Flag[]; facts: Fact[]; documents: Doc[] }): Brief {
  const { project, flags, facts, documents } = input;
  const kind = (k: string) => facts.filter((f) => f.kind === k);
  const company = cleanName(project.title) || project.title;

  const tradeRow = (f: Fact): Row => ({
    name: cleanName(String(p(f).counterparty_name ?? f.subject?.name ?? "")),
    year: String(p(f).year ?? ""),
    rank: String(p(f).rank ?? ""),
    amount: raw(p(f).amount),
    share: pct(p(f).share),
  });
  const dedupe = (rows: Row[], key: (r: Row) => string) => {
    const seen = new Set<string>();
    return rows.filter((r) => (seen.has(key(r)) ? false : (seen.add(key(r)), true)));
  };
  const customers = dedupe(kind("top_customer").map(tradeRow), (r) => `${keyOf(r.name)}${r.year}`).sort(byYearRank);
  const suppliers = dedupe(kind("top_supplier").map(tradeRow), (r) => `${keyOf(r.name)}${r.year}`).sort(byYearRank);

  // CN-04: same party on both the customer and supplier lists.
  const ignored = new Set<string>();
  const both = new Map<string, Finding>();
  for (const f of flags.filter((x) => x.rule_id === "CN-04" && x.outcome === "hit")) {
    const name = cleanName(f.subject?.name);
    if (PLACEHOLDER.test(name)) { ignored.add(name); continue; }
    const k = keyOf(name);
    if (both.has(k)) continue;
    const sell = customers.filter((r) => keyOf(r.name) === k);
    const buy = suppliers.filter((r) => keyOf(r.name) === k);
    const quotes = facts
      .filter((x) => (x.kind === "top_customer" || x.kind === "top_supplier") && keyOf(String(p(x).counterparty_name ?? "")) === k)
      .map((x) => evidenceOf(x.quote));
    const echo = sell.find((c) => buy.some((b) => b.year === c.year && b.amount === c.amount && c.amount));
    const caution = echo ? `注意：${echo.year} 年客户与供应商金额相同（${echo.amount}），可能为抽取误差，请核对原文。` : "";
    both.set(k, {
      ruleId: "CN-04", severity: "high", title: "既是客户又是供应商", subject: name,
      why: `${name} 在报告期内同时出现在发行人前五大客户和前五大供应商名单中（客户 ${sell.length} 个年度、供应商 ${buy.length} 个年度）。购销双向往来可能存在交易实质、定价公允性或收入真实性问题。${caution}`,
      action: "核查购销合同与业务实质，比较双向交易价格与第三方价格，取得对方的确认函；必要时函证并走访。",
      rows: [...sell.map((r) => ({ ...r, side: "客户" })), ...buy.map((r) => ({ ...r, side: "供应商" }))],
      evidence: uniqEvidence(quotes),
    });
  }

  // CN-11: holding platforms / nominee or trust holdings — one combined notice.
  const platforms = flags.filter((x) => x.rule_id === "CN-11" && x.outcome === "hit");
  const notices: Finding[] = [];
  if (platforms.length) {
    const names = [...new Map(platforms.map((f) => [keyOf(f.object?.name ?? ""), cleanName(f.object?.name)])).values()]
      .filter((n) => n && keyOf(n) !== keyOf(company));
    const keys = new Set(names.map(keyOf));
    const quotes = facts
      .filter((x) => (x.kind === "trust_or_platform" || x.kind === "shareholder") && keys.has(keyOf(x.subject?.name ?? String(p(x).holder_name ?? ""))))
      .map((x) => evidenceOf(x.quote));
    notices.push({
      ruleId: "CN-11", severity: "info", title: "股东中存在持股平台或私募基金", subject: `${names.length} 个股东`,
      why: `发行人股东中有 ${names.length} 个合伙企业、持股平台或私募基金类主体，需穿透至最终出资人，确认是否存在代持、利益输送或不适格股东。`,
      action: "取得各平台的合伙协议和出资人名册，逐层穿透到自然人或国资主体；核对私募基金备案。",
      rows: names.map((name) => ({ name })),
      evidence: uniqEvidence(quotes, 3),
    });
  }

  const gaps: Gap[] = flags
    .filter((f) => f.outcome === "data_insufficient")
    .map((f) => ({ ruleId: f.rule_id, title: f.title, need: (f.missing_requirements ?? []).map((m) => NEED[m] ?? m).join("；") }));

  const shareholders = dedupe(
    kind("shareholder")
      .filter((f) => keyOf(String(p(f).company_name ?? "")) === keyOf(company))
      .map((f) => ({
        name: cleanName(String(p(f).holder_name ?? f.subject?.name ?? "")),
        full: cleanName(f.subject?.name),
        ratio: pct(p(f).ratio),
        type: p(f).holder_type === "natural_person" ? "自然人" : "机构",
      })),
    (r) => keyOf(r.name),
  ).sort((a, b) => parseFloat(b.ratio) - parseFloat(a.ratio));

  const related = dedupe(
    kind("disclosed_related_party").map((f) => ({ name: cleanName(String(p(f).party_name ?? "")), relation: String(p(f).relation_text ?? "") })),
    (r) => keyOf(r.name),
  );
  const officers = dedupe(
    kind("officer").map((f) => ({ name: String(p(f).person_name ?? ""), position: String(p(f).position_text ?? "") })),
    (r) => r.name,
  );
  const subsidiaries = dedupe(
    kind("subsidiary").map((f) => ({ name: cleanName(String(p(f).subsidiary_name ?? "")), ratio: pct(p(f).ratio) })),
    (r) => keyOf(r.name),
  );
  const transactions = kind("related_transaction").map((f) => ({
    name: cleanName(String(p(f).counterparty_name ?? "")),
    year: String(p(f).year ?? ""),
    amount: raw(p(f).amount),
  }));

  return {
    company,
    findings: [...both.values()],
    notices,
    ignored: [...ignored],
    gaps,
    shareholders, customers, suppliers, related, officers, subsidiaries, transactions,
    documents: documents.map((d) => ({ title: d.title, pages: d.page_count ?? 0, status: d.parse_status })),
    stats: {
      documents: documents.length,
      pages: documents.reduce((s, d) => s + (d.page_count ?? 0), 0),
      facts: facts.length,
      rules: new Set(flags.map((f) => f.rule_id)).size,
    },
  };
}
