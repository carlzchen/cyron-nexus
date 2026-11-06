/** One-step report: agents gather project data in parallel, then a conclusion-first brief. */
import { useMemo, useState, useEffect, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { api, unwrap } from "@/api/client";
import { loadAllPages } from "@/api/pagination";
import { buildBrief, shortDoc, type Brief, type Evidence, type Finding, type Row } from "./model";
import { downloadWord } from "./word";
import { Shell } from "./Shell";
import { GraphCanvas } from "@/pages/graph/GraphCanvas";

const RUNNING = new Set(["created", "ingesting", "parsing", "extracting", "enriching", "graphing", "ruling"]);

function useTimed<T>(key: unknown[], fn: () => Promise<T>, enabled = true) {
  return useQuery({
    queryKey: key,
    enabled,
    queryFn: async () => {
      const t0 = performance.now();
      const data = await fn();
      return { data, ms: performance.now() - t0 };
    },
  });
}

export function verdictOf(b: Brief): string {
  const n = b.findings.length;
  const head = n
    ? `发现 ${n} 项需重点关注的事项：${b.findings.slice(0, 3).map((f) => f.subject).join("、")}${n > 3 ? " 等" : ""}同时是发行人的客户和供应商，需核实交易实质与定价公允性。`
    : "未发现客户、供应商与发行人之间的高风险关联迹象。";
  const tail = [
    b.notices.length ? `${b.notices.length} 项一般提示（股东中的持股平台需穿透）` : "",
    b.gaps.length ? `${b.gaps.length} 项规则因缺少工商数据无法判断` : "",
  ].filter(Boolean);
  return tail.length ? `${head}另有 ${tail.join("，")}。` : head;
}

export default function BriefPage() {
  const { id = "" } = useParams<{ id: string }>();
  const path = { project_id: id };
  const project = useTimed(["bf-project", id], async () => unwrap(await api.GET("/projects/{project_id}", { params: { path } })));
  const running = project.data ? RUNNING.has(project.data.data.status) : false;
  const ready = Boolean(project.data) && !running;
  const docs = useTimed(["bf-docs", id], async () => unwrap(await api.GET("/projects/{project_id}/documents", { params: { path } })), ready);
  const flags = useTimed(["bf-flags", id], async () => (await loadAllPages((page, size) => api.GET("/projects/{project_id}/flags", { params: { path, query: { page, size } } }).then(unwrap))).items, ready);
  const facts = useTimed(["bf-facts", id], async () => (await loadAllPages((page, size) => api.GET("/projects/{project_id}/facts", { params: { path, query: { page, size } } }).then(unwrap))).items, ready);
  const tasks = useQuery({
    queryKey: ["bf-tasks", id], enabled: running, refetchInterval: 5000,
    queryFn: async () => unwrap(await api.GET("/projects/{project_id}/tasks", { params: { path } })),
  });

  const brief = useMemo(() => {
    if (!project.data || !docs.data || !flags.data || !facts.data) return null;
    const t0 = performance.now();
    const b = buildBrief({ project: project.data.data, documents: docs.data.data, flags: flags.data.data, facts: facts.data.data });
    return { b, ms: performance.now() - t0 };
  }, [project.data, docs.data, flags.data, facts.data]);

  const [reveal, setReveal] = useState(false);
  useEffect(() => {
    if (!brief) return;
    const timer = setTimeout(() => setReveal(true), 700);
    return () => clearTimeout(timer);
  }, [brief]);

  const error = project.error ?? docs.error ?? flags.error ?? facts.error;
  if (error) return <Shell><div className="bf-wrap"><p className="bf-error">加载失败：{String((error as Error).message ?? error)}</p></div></Shell>;

  if (running && project.data) {
    const list = tasks.data ?? [];
    const done = list.filter((t) => t.status === "succeeded" || t.status === "skipped").length;
    return (
      <Shell>
        <div className="bf-wrap bf-center">
          <p className="bf-kicker">深度分析进行中</p>
          <h1 className="bf-h1">{project.data.data.title}</h1>
          <p className="bf-sub">正在下载并解析招股书、问询回复等公开文件，这一步需要较长时间。完成后此页面会自动生成报告。</p>
          <div className="bf-bar"><span style={{ width: `${list.length ? (done / list.length) * 100 : 3}%` }} /></div>
          <p className="bf-muted">已完成 {done} / {list.length || "—"} 个任务 · 当前阶段：{project.data.data.status}</p>
        </div>
      </Shell>
    );
  }

  const agents: { name: string; desc: string; q: { data?: { ms: number } } | null; note?: string }[] = [
    { name: "文件 Agent", desc: "读取招股书、问询回复、法律意见书", q: docs, note: docs.data && `${docs.data.data.length} 份文件` },
    { name: "规则核查 Agent", desc: "运行关联关系与交易核查规则", q: flags, note: flags.data && `${flags.data.data.length} 条结果` },
    { name: "股权与关联方 Agent", desc: "汇总股东、客户、供应商、关联方", q: facts, note: facts.data && `${facts.data.data.length} 条事实` },
    { name: "报告撰写 Agent", desc: "生成结论与核查建议", q: brief ? { data: { ms: brief.ms } } : null },
  ];

  if (!reveal || !brief) {
    return (
      <Shell>
        <div className="bf-wrap bf-center">
          <p className="bf-kicker">正在生成报告</p>
          <h1 className="bf-h1">{project.data?.data.title ?? "…"}</h1>
          <ul className="bf-agents">
            {agents.map((a) => (
              <li key={a.name} className={a.q?.data ? "done" : "busy"}>
                <i />
                <div><b>{a.name}</b><span>{a.desc}</span></div>
                <em>{a.q?.data ? `${a.note ?? "完成"} · ${(a.q.data.ms / 1000).toFixed(1)}s` : "进行中…"}</em>
              </li>
            ))}
          </ul>
        </div>
      </Shell>
    );
  }

  return <Report id={id} b={brief.b} />;
}

function Ev({ id, e }: { id: string; e: Evidence }) {
  const q = new URLSearchParams({ document_id: e.documentId, page: String(e.page), quote: e.text.slice(0, 60) });
  return (
    <Link className="bf-ev" to={`/projects/${id}/documents?${q}`}>
      <span>{shortDoc(e.document)} · 第 {e.page} 页</span>
      <q>{e.text.slice(0, 120)}</q>
    </Link>
  );
}

function Table({ rows, cols, limit = 12 }: { rows: Row[]; cols: [string, string][]; limit?: number }) {
  const [all, setAll] = useState(false);
  if (!rows.length) return <p className="bf-muted">暂无数据</p>;
  const shown = all ? rows : rows.slice(0, limit);
  return (
    <>
      <table className="bf-table">
        <thead><tr>{cols.map(([, l]) => <th key={l}>{l}</th>)}</tr></thead>
        <tbody>{shown.map((r, i) => <tr key={i}>{cols.map(([k]) => <td key={k}>{r[k]}</td>)}</tr>)}</tbody>
      </table>
      {rows.length > limit && <button type="button" className="bf-more" onClick={() => setAll(!all)}>{all ? "收起" : `展开全部 ${rows.length} 条`}</button>}
    </>
  );
}

function FindingCard({ id, f, n }: { id: string; f: Finding; n: number }) {
  const trade = f.rows.length > 0 && f.rows[0].side;
  return (
    <article className={`bf-card sev-${f.severity}`}>
      <header><span className="bf-no">{String(n).padStart(2, "0")}</span><div><p className="bf-tag">{f.ruleId} · {f.title}</p><h3>{f.subject}</h3></div></header>
      <p>{f.why}</p>
      {trade ? <Table rows={f.rows} cols={[["side", "身份"], ["year", "年度"], ["rank", "排名"], ["amount", "金额"], ["share", "占比"]]} />
        : <div className="bf-chips">{f.rows.map((r) => <span key={r.name}>{r.name}</span>)}</div>}
      <div className="bf-action"><b>建议动作</b>{f.action}</div>
      {f.evidence.length > 0 && <div className="bf-evs">{f.evidence.map((e) => <Ev key={`${e.documentId}${e.page}`} id={id} e={e} />)}</div>}
    </article>
  );
}

function Section({ title, count, children }: { title: string; count?: number; children: ReactNode }) {
  return <section className="bf-sec"><h2>{title}{count != null && <small>{count}</small>}</h2>{children}</section>;
}

const TABS: { key: keyof Brief; label: string; cols: [string, string][] }[] = [
  { key: "shareholders", label: "股东", cols: [["name", "股东"], ["type", "类型"], ["ratio", "持股比例"]] },
  { key: "customers", label: "前五大客户", cols: [["year", "年度"], ["rank", "排名"], ["name", "客户"], ["amount", "金额"], ["share", "占比"]] },
  { key: "suppliers", label: "前五大供应商", cols: [["year", "年度"], ["rank", "排名"], ["name", "供应商"], ["amount", "金额"], ["share", "占比"]] },
  { key: "related", label: "已披露关联方", cols: [["name", "关联方"], ["relation", "关联关系"]] },
  { key: "officers", label: "董监高", cols: [["name", "姓名"], ["position", "职务"]] },
  { key: "subsidiaries", label: "子公司", cols: [["name", "公司"], ["ratio", "持股"]] },
  { key: "transactions", label: "关联交易", cols: [["year", "年度"], ["name", "对方"], ["amount", "金额"]] },
];

function MiniGraph({ id }: { id: string }) {
  const graph = useQuery({
    queryKey: ["bf-graph", id],
    queryFn: async () => unwrap(await api.GET("/projects/{project_id}/graph", { params: { path: { project_id: id }, query: { depth: 2, include_weak: true } } })),
  });
  if (graph.isLoading) return <p className="bf-muted">正在加载关系图…</p>;
  if (!graph.data?.nodes.length) return <p className="bf-muted">暂无关系数据</p>;
  return <GraphCanvas subgraph={graph.data} height={460} />;
}

function Report({ id, b }: { id: string; b: Brief }) {
  const [tab, setTab] = useState(0);
  const verdict = verdictOf(b);
  const generatedAt = new Date().toLocaleString("zh-CN", { hour12: false });
  const active = TABS[tab];
  return (
    <Shell>
      <div className="bf-wrap bf-in">
        <div className="bf-hero">
          <div>
            <p className="bf-kicker">关联关系核查报告 · {generatedAt}</p>
            <h1 className="bf-h1">{b.company}</h1>
            <p className="bf-sub">依据 {b.stats.documents} 份公开文件、{b.stats.pages.toLocaleString()} 页、{b.stats.facts.toLocaleString()} 条抽取事实，运行 {b.stats.rules} 类核查规则。</p>
          </div>
          <div className="bf-actions">
            <button type="button" className="bf-primary" onClick={() => downloadWord(b, verdict, generatedAt)}>下载 Word 报告</button>
            <Link to={`/projects/${id}/graph`}>关系图</Link>
            <Link to={`/projects/${id}`}>工作台</Link>
          </div>
        </div>

        <div className="bf-verdict">
          <p className="bf-label">核查结论</p>
          <p>{verdict}</p>
          <div className="bf-kpis">
            <div className="k-high"><b>{b.findings.length}</b><span>重点关注</span></div>
            <div className="k-info"><b>{b.notices.length}</b><span>一般提示</span></div>
            <div className="k-gap"><b>{b.gaps.length}</b><span>资料缺口</span></div>
            <div><b>{b.related.length}</b><span>已披露关联方</span></div>
          </div>
        </div>

        <Section title="重点关注事项" count={b.findings.length}>
          {b.findings.length ? b.findings.map((f, i) => <FindingCard key={f.subject} id={id} f={f} n={i + 1} />) : <p className="bf-muted">未发现高风险事项。</p>}
          {b.ignored.length > 0 && <p className="bf-muted">已忽略 {b.ignored.length} 个匿名披露的主体（{b.ignored.join("、")}）：招股书未披露真实名称，无法比对。</p>}
        </Section>

        {b.notices.length > 0 && <Section title="一般提示" count={b.notices.length}>{b.notices.map((f, i) => <FindingCard key={f.ruleId} id={id} f={f} n={i + 1} />)}</Section>}

        <Section title="关系图"><MiniGraph id={id} /></Section>

        <Section title="资料缺口" count={b.gaps.length}>
          <div className="bf-gaps">
            {b.gaps.map((g) => <div key={g.ruleId}><p className="bf-tag">{g.ruleId}</p><b>{g.title}</b><span>需补充：{g.need}</span></div>)}
          </div>
        </Section>

        <Section title="核查底稿数据">
          <div className="bf-tabs">
            {TABS.map((t, i) => <button type="button" key={t.key} className={i === tab ? "on" : ""} onClick={() => setTab(i)}>{t.label}<small>{(b[t.key] as Row[]).length}</small></button>)}
          </div>
          <Table key={active.key} rows={b[active.key] as Row[]} cols={active.cols} />
        </Section>

        <p className="bf-foot">本报告由 Cyron Nexus 根据公开披露文件自动生成，所列事项为核查线索，需经项目组复核后方可作为结论使用。</p>
      </div>
    </Shell>
  );
}
