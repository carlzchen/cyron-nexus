/** Quick report for any A-share listed company: seconds, public structured data, sanctions screening. */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { Shell } from "@/pages/brief/Shell";
import { DOC_CSS, esc, saveDoc, table } from "@/pages/brief/word";
import type { Row } from "@/pages/brief/model";

type Report = Schemas["QuickReport"];
interface QFinding { severity: string; code: string; title: string; subject: string; why: string; action: string; rows: Row[] }
interface QAgent { name: string; desc: string; seconds: number; note: string }

const PLACEHOLDER_AGENTS = [
  ["检索 Agent", "名称解析为证券代码"], ["工商信息 Agent", "注册信息、法定代表人、中介机构"], ["股权 Agent", "前十大股东与实际控制人"],
  ["董监高 Agent", "高管名单与增减持"], ["制裁筛查 Agent", "OpenSanctions 名单比对"],
];

const rows = (v: unknown) => (Array.isArray(v) ? (v as Row[]) : []);
const str = (v: unknown) => (v == null ? "" : String(v));

export function quickVerdict(r: Report): string {
  const f = r.findings as unknown as QFinding[];
  const high = f.filter((x) => x.severity === "high");
  const medium = f.filter((x) => x.severity === "medium");
  const name = str(r.company.short_name || r.company.name);
  const head = high.length
    ? `${name} 存在 ${high.length} 项高风险事项：${high.map((x) => x.title).join("、")}，建议在开展业务前完成人工核实。`
    : medium.length
      ? `${name} 未命中制裁名单，有 ${medium.length} 项需关注事项：${medium.map((x) => x.title).join("、")}。`
      : `${name} 未命中制裁名单，未发现高风险关联迹象。`;
  const info = f.length - high.length - medium.length;
  const tail = [high.length && medium.length ? `${medium.length} 项需关注事项（${medium.map((x) => x.title).join("、")}）` : "", info ? `${info} 项一般提示` : ""].filter(Boolean);
  return tail.length ? `${head}另有 ${tail.join("，")}。` : head;
}

function wordHtml(r: Report, verdict: string, at: string): string {
  const c = r.company as Record<string, unknown>;
  const f = r.findings as unknown as QFinding[];
  const s = r.screening as Record<string, unknown>;
  const profile = [["公司全称", c.name], ["证券代码", c.code], ["行业", c.industry], ["法定代表人", c.legal_person], ["董事长", c.chairman], ["总经理", c.president], ["成立日期", c.found_date], ["上市日期", c.listing_date], ["注册地址", c.reg_address], ["律师事务所", c.law_firm], ["会计师事务所", c.auditor]]
    .map(([k, v]) => ({ k: str(k), v: str(v) }));
  return `<html><head><meta charset="utf-8"><style>${DOC_CSS}</style></head><body>
<p class=muted>CYRON NEXUS · 上市公司快速核查报告</p><h1>${esc(str(c.name))}</h1>
<p class=muted>生成时间 ${esc(at)} · 数据来源：东方财富 F10 公开数据（截至 ${esc(str(r.as_of))}）、OpenSanctions（${esc(str(s.list_date))}）。自动生成的核查线索，需人工复核。</p>
<h2>一、核查结论</h2><div class=verdict>${esc(verdict)}</div>
<h2>二、发现事项（${f.length}）</h2>${f.map((x, i) => `<h3>${i + 1}. ${esc(x.title)}：${esc(x.subject)}</h3><p><b>为什么关注：</b>${esc(x.why)}</p>${x.rows.length ? table(x.rows, [["name", "名称"], ["role", "身份/说明"]]) : ""}<p><b>建议动作：</b>${esc(x.action)}</p>`).join("") || "<p>未发现需关注事项。</p>"}
<h2>三、公司概况</h2>${table(profile, [["k", "项目"], ["v", "内容"]])}
<h2>四、实际控制人</h2>${table(rows(r.controllers), [["name", "实际控制人"], ["ratio", "持股比例"]])}
<h2>五、前十大股东（${esc(str(r.as_of))}）</h2>${table(rows(r.shareholders), [["rank", "排名"], ["name", "股东"], ["ratio", "持股比例"], ["shares_type", "股份类型"]])}
<h2>六、董监高</h2>${table(rows(r.executives), [["name", "姓名"], ["position", "职务"], ["since", "任职日期"]])}
<h2>七、制裁筛查</h2><p>共比对 ${esc(str(s.screened))} 个名称，命中 ${rows(s.matches).length} 条。</p>${table(rows(s.matches), [["name", "名称"], ["role", "身份"], ["listed_name", "名单条目"], ["datasets", "名单"]])}
</body></html>`;
}

function Tbl({ data, cols }: { data: Row[]; cols: [string, string][] }) {
  if (!data.length) return <p className="bf-muted">暂无数据</p>;
  return (
    <table className="bf-table">
      <thead><tr>{cols.map(([, l]) => <th key={l}>{l}</th>)}</tr></thead>
      <tbody>{data.map((r, i) => <tr key={i}>{cols.map(([k]) => <td key={k}>{str(r[k])}</td>)}</tr>)}</tbody>
    </table>
  );
}

export default function QuickPage() {
  const [params] = useSearchParams();
  const q = (params.get("q") ?? "").trim();
  const report = useQuery({
    queryKey: ["quick", q], enabled: q.length >= 2, staleTime: 10 * 60_000, retry: 0,
    queryFn: async () => unwrap(await api.GET("/quick-report", { params: { query: { q } } })),
  });
  const [tab, setTab] = useState(0);

  if (!report.data) {
    const failed = report.error ? String((report.error as { detail?: string; message?: string }).detail ?? (report.error as Error).message ?? "查询失败") : "";
    return (
      <Shell>
        <div className="bf-wrap bf-center">
          <p className="bf-kicker">{failed ? "未能生成报告" : "正在生成报告"}</p>
          <h1 className="bf-h1">{q}</h1>
          {failed ? (
            <><p className="bf-error">{failed}</p><p className="bf-sub">快速报告支持沪深北 A 股上市公司。拟上市企业请回首页从“交易所申报企业”中选择，走深度分析。</p><p><Link to="/">← 返回首页</Link></p></>
          ) : (
            <ul className="bf-agents">{PLACEHOLDER_AGENTS.map(([name, desc]) => <li key={name} className="busy"><i /><div><b>{name}</b><span>{desc}</span></div><em>进行中…</em></li>)}</ul>
          )}
        </div>
      </Shell>
    );
  }

  const r = report.data;
  const c = r.company as Record<string, unknown>;
  const findings = r.findings as unknown as QFinding[];
  const agents = r.agents as unknown as QAgent[];
  const s = r.screening as Record<string, unknown>;
  const verdict = quickVerdict(r);
  const at = new Date().toLocaleString("zh-CN", { hour12: false });
  const tabs: { label: string; data: Row[]; cols: [string, string][] }[] = [
    { label: "前十大股东", data: rows(r.shareholders), cols: [["rank", "排名"], ["name", "股东"], ["ratio", "持股比例"], ["shares_type", "股份类型"]] },
    { label: "实际控制人", data: rows(r.controllers), cols: [["name", "实际控制人"], ["ratio", "持股比例"]] },
    { label: "董监高", data: rows(r.executives), cols: [["name", "姓名"], ["position", "职务"], ["since", "任职日期"]] },
    { label: "增减持", data: rows(r.dealings), cols: [["date", "日期"], ["name", "变动人"], ["executive", "相关高管"], ["change", "变动股数"], ["way", "方式"]] },
    { label: "制裁筛查", data: rows(s.matches), cols: [["name", "名称"], ["role", "身份"], ["listed_name", "名单条目"], ["datasets", "名单"], ["score", "相似度"]] },
  ];
  const high = findings.filter((f) => f.severity === "high").length;
  const medium = findings.filter((f) => f.severity === "medium").length;

  return (
    <Shell>
      <div className="bf-wrap bf-in">
        <div className="bf-hero">
          <div>
            <p className="bf-kicker">上市公司快速核查 · {str(c.code)} · 用时 {r.seconds.toFixed(1)} 秒</p>
            <h1 className="bf-h1">{str(c.name)}</h1>
            <p className="bf-sub">{str(c.industry)} · 成立于 {str(c.found_date)} · {str(c.listing_date)} 上市 · 数据截至 {str(r.as_of)}</p>
          </div>
          <div className="bf-actions">
            <button type="button" className="bf-primary" onClick={() => saveDoc(wordHtml(r, verdict, at), `${str(c.short_name)}-快速核查报告.doc`)}>下载 Word 报告</button>
            <Link to="/">再查一家</Link>
          </div>
        </div>

        <ul className="bf-agents bf-agents-row">
          {agents.map((a) => <li key={a.name} className="done"><i /><div><b>{a.name}</b><span>{a.note || a.desc}</span></div><em>{a.seconds.toFixed(2)}s</em></li>)}
        </ul>

        <div className="bf-verdict">
          <p className="bf-label">核查结论</p>
          <p>{verdict}</p>
          <div className="bf-kpis">
            <div className="k-high"><b>{high}</b><span>高风险</span></div>
            <div className="k-gap"><b>{medium}</b><span>需关注</span></div>
            <div className="k-info"><b>{findings.length - high - medium}</b><span>一般提示</span></div>
            <div><b>{str(s.screened)}</b><span>名称已筛查</span></div>
          </div>
        </div>

        <section className="bf-sec">
          <h2>发现事项<small>{findings.length}</small></h2>
          {findings.length === 0 && <p className="bf-muted">未发现需关注事项。</p>}
          {findings.map((f, i) => (
            <article key={f.code} className={`bf-card sev-${f.severity === "high" ? "high" : f.severity === "medium" ? "high" : "info"}`}>
              <header><span className="bf-no">{String(i + 1).padStart(2, "0")}</span><div><p className="bf-tag">{f.code} · {f.title}</p><h3>{f.subject}</h3></div></header>
              <p>{f.why}</p>
              {f.rows.length > 0 && <div className="bf-chips">{f.rows.map((x, j) => <span key={j}>{x.name}{x.role ? ` · ${x.role}` : ""}{x.datasets ? ` · ${x.datasets}` : ""}</span>)}</div>}
              <div className="bf-action"><b>建议动作</b>{f.action}</div>
            </article>
          ))}
        </section>

        <section className="bf-sec">
          <h2>公司概况</h2>
          <div className="bf-profile">
            {[["法定代表人", c.legal_person], ["董事长", c.chairman], ["总经理", c.president], ["注册资本", c.reg_capital ? `${str(c.reg_capital)} 万元` : ""], ["员工人数", c.employees], ["律师事务所", c.law_firm], ["会计师事务所", c.auditor], ["注册地址", c.reg_address]]
              .map(([k, v]) => <div key={str(k)}><span>{str(k)}</span><b>{str(v) || "—"}</b></div>)}
          </div>
          {str(c.profile) && <p className="bf-sub" style={{ marginTop: 14 }}>{str(c.profile)}</p>}
        </section>

        <section className="bf-sec">
          <h2>核查底稿数据</h2>
          <div className="bf-tabs">{tabs.map((t, i) => <button type="button" key={t.label} className={i === tab ? "on" : ""} onClick={() => setTab(i)}>{t.label}<small>{t.data.length}</small></button>)}</div>
          <Tbl data={tabs[tab].data} cols={tabs[tab].cols} />
        </section>

        <p className="bf-foot">数据来源：{rows(r.sources).length ? "东方财富 F10 公开数据" : ""}、OpenSanctions（{str(s.list_date)}，CC BY-NC，非商业使用）。快速报告不读取招股书和年报，深度核查请使用项目工作台。</p>
      </div>
    </Shell>
  );
}
