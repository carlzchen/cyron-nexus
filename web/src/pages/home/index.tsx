/** Landing page: type a company name, get a report. Everything else lives in the workbench. */
import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { loadAllPages } from "@/api/pagination";
import { useMe } from "@/api/hooks";
import { cleanName } from "@/pages/brief/model";
import { Shell } from "@/pages/brief/Shell";

const EXCHANGE: Record<string, string> = { sse: "上交所", szse: "深交所", bse: "北交所", hkex: "港交所" };

export default function HomePage() {
  const navigate = useNavigate();
  const me = useMe();
  const [q, setQ] = useState("");
  const [debounced, setDebounced] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(q.trim()), 300);
    return () => clearTimeout(timer);
  }, [q]);

  const projects = useQuery({
    queryKey: ["home-projects"],
    queryFn: async () => (await loadAllPages((page, size) => api.GET("/projects", { params: { query: { page, size } } }).then(unwrap))).items,
  });
  const issuers = useQuery({
    queryKey: ["home-issuers", debounced],
    enabled: debounced.length >= 2,
    queryFn: async (): Promise<Schemas["IssuerCandidate"][]> => unwrap(await api.GET("/issuers/search", { params: { query: { q: debounced } } })).items,
  });

  const known = useMemo(() => {
    const all = (projects.data ?? []).filter((p) => !String(p.scenario).startsWith("kyb"));
    const needle = q.trim();
    return (needle ? all.filter((p) => p.title.includes(needle)) : all).slice(0, 6);
  }, [projects.data, q]);
  const knownRefs = new Set((projects.data ?? []).map((p) => `${p.exchange}:${p.external_ref}`));
  const fresh = (issuers.data ?? []).filter((c) => !knownRefs.has(`${c.exchange}:${c.external_ref}`)).slice(0, 6);

  const create = useMutation({
    mutationFn: async (c: Schemas["IssuerCandidate"]) => {
      const group = me.data?.groups[0]?.id;
      if (!group) throw new Error("当前账号没有项目组，无法新建");
      return unwrap(await api.POST("/projects", { body: { exchange: c.exchange, external_ref: c.external_ref, group_id: group, title: c.name } }));
    },
    onSuccess: (p) => navigate(`/brief/${p.id}`),
  });

  const needle = q.trim();
  const exact = known.find((p) => cleanName(p.title) === needle || p.title === needle);
  const quick = () => navigate(`/quick?q=${encodeURIComponent(needle)}`);
  // Enter: a company we already analysed opens its deep report; anything else gets the quick report.
  const submit = () => {
    if (exact) navigate(`/brief/${exact.id}`);
    else if (needle.length >= 2) quick();
    else if (known[0]) navigate(`/brief/${known[0].id}`);
  };

  return (
    <Shell>
      <div className="hm" data-testid="page-home">
        <p className="bf-kicker">IPO 尽调 · 关联关系核查</p>
        <h1>输入公司名称，<br />生成关联关系核查报告</h1>
        <p className="hm-sub">自动读取招股书与问询回复，识别隐藏关联方、客户供应商重叠和持股平台，给出结论、证据页码和核查建议。</p>
        <form className="hm-search" onSubmit={(e) => { e.preventDefault(); submit(); }}>
          <input autoFocus value={q} onChange={(e) => setQ(e.target.value)} placeholder="公司全称、简称或股票代码，例如：宁德时代" />
          <button type="submit" disabled={q.trim().length < 2 && !known.length}>生成报告</button>
        </form>
        {create.error && <p className="bf-error">{String((create.error as Error).message ?? "新建失败")}</p>}

        <div className="hm-list">
          {needle.length >= 2 && !exact && (
            <>
              <p className="hm-h">上市公司 · 秒级快速报告</p>
              <button type="button" className="hm-quick" onClick={quick}>
                <b>{needle}</b>
                <span>工商信息、前十大股东、实际控制人、董监高、制裁筛查 · 约 3 秒</span>
                <em>快速报告 →</em>
              </button>
            </>
          )}
          {known.length > 0 && <p className="hm-h">{q.trim() ? "已有数据 · 秒出报告" : "最近的公司"}</p>}
          {known.map((p) => (
            <button type="button" key={p.id} onClick={() => navigate(`/brief/${p.id}`)}>
              <b>{cleanName(p.title)}</b>
              <span>{(p.exchange && EXCHANGE[p.exchange]) || p.exchange} · {p.board ?? ""} · {p.external_ref}</span>
              <em>查看报告 →</em>
            </button>
          ))}
          {fresh.length > 0 && <p className="hm-h">交易所申报企业 · 需深度分析</p>}
          {fresh.map((c) => (
            <button type="button" key={`${c.exchange}${c.external_ref}`} disabled={create.isPending} onClick={() => create.mutate(c)}>
              <b>{c.name}</b>
              <span>{EXCHANGE[c.exchange] ?? c.exchange} · {c.audit_status ?? ""}{c.sponsor ? ` · 保荐：${c.sponsor}` : ""}</span>
              <em>{create.isPending ? "创建中…" : "开始分析 →"}</em>
            </button>
          ))}
          {debounced.length >= 2 && issuers.isFetching && <p className="bf-muted">正在检索交易所申报企业…</p>}
        </div>
      </div>
    </Shell>
  );
}
