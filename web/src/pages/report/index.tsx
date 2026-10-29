import { Alert, Button, Card, List, Space, Spin, Table, Tag, Typography } from "antd";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { loadAllPages } from "@/api/pagination";
import { ProblemAlert } from "@/components";
import { FACT_KIND_LABELS } from "@/pages/facts";

/** Live, unapproved project summary. This does not change reviews or create an official export. */
export default function ReportPage() {
  const { id = "" } = useParams<{ id: string }>();
  const report = useQuery({
    queryKey: ["project-report", id], enabled: Boolean(id),
    queryFn: async () => {
      const path = { project_id: id };
      const [project, documents, issues, flags, facts] = await Promise.all([
        api.GET("/projects/{project_id}", { params: { path } }).then(unwrap),
        api.GET("/projects/{project_id}/documents", { params: { path } }).then(unwrap),
        api.GET("/projects/{project_id}/issues", { params: { path } }).then(unwrap),
        loadAllPages((page, size) => api.GET("/projects/{project_id}/flags", { params: { path, query: { page, size } } }).then(unwrap)),
        loadAllPages((page, size) => api.GET("/projects/{project_id}/facts", { params: { path, query: { page, size } } }).then(unwrap)),
      ]);
      return { project, documents, issues, flags: flags.items, facts: facts.items, generatedAt: new Date() };
    },
  });
  const data = report.data;
  if (report.isPending) return <Spin tip="正在汇总项目资料和证据…" />;
  if (!data) return <ProblemAlert error={report.error} />;
  const open = data.flags.filter((f) => f.review_status === "open");
  const attention = data.documents.reduce((n, doc) => n + doc.pages_needing_attention, 0);
  const counts = data.facts.reduce<Record<string, number>>((acc, fact) => { acc[fact.kind] = (acc[fact.kind] ?? 0) + 1; return acc; }, {});
  const unverified = data.facts.filter((fact) => fact.verify_status !== "verified").length;
  const status = (doc: Schemas["ProjectDocument"]) => ({ parsed: "已解析", partial: "部分完成", pending: "待解析", parsing: "解析中", failed: "失败" }[doc.parse_status] ?? doc.parse_status);
  const markdown = () => {
    const lines = [`# ${data.project.title} — 自动核查草稿`, "", `生成时间：${data.generatedAt.toLocaleString("zh-CN")}；运行次数：${data.project.current_run_no}`, "", "本报告由现有项目数据自动汇总，未经人工批准。引用校验不等同事实真实性；规则命中仅为核查线索。", "", `文档 ${data.documents.length} 份；需关注页面 ${attention} 页；事实 ${data.facts.length} 条，其中 ${unverified} 条未通过精确校验；未处理提示 ${open.length} 条。`, "", "## 文档状态", ...data.documents.map((d) => `- ${d.title}：${status(d)}，${d.page_count ?? "未知"} 页，${d.pages_needing_attention} 页需关注`), "", "## 风险与资料不足", ...data.flags.map((f) => `- ${f.rule_id} ${f.title}：${f.subject?.name ?? f.object?.name ?? "未指定主体"}；${f.outcome}；${f.review_status}`), "", "## 事实类型统计", ...Object.entries(counts).map(([kind, count]) => `- ${FACT_KIND_LABELS[kind as Schemas["FactKind"]] ?? kind}：${count} 条`), "", "## 证据摘录（最多 30 条）", ...data.facts.slice(0, 30).map((f) => `- ${FACT_KIND_LABELS[f.kind] ?? f.kind}；${f.verify_status}；${f.quote.document_title ?? f.quote.document_id} 第 ${f.quote.page_start} 页：${f.quote.text.replace(/\s+/g, " ")}`), "", "本摘要不会触发重新抽取、建图或规则计算。请核对原文、完成复核后使用正式底稿导出。"];
    const url = URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/markdown;charset=utf-8" }));
    const a = document.createElement("a"); a.href = url; a.download = `项目核查草稿-${id}.md`; a.click(); URL.revokeObjectURL(url);
  };
  return <Space direction="vertical" size="large" style={{ width: "100%" }}>
    <Typography.Title level={3}>自动核查报告草稿</Typography.Title>
    <Alert type="warning" showIcon message="未批准的自动汇总，不是最终尽调结论" description="引用自动校验不等于人工核实。页面草稿写回后不会自动重新抽取事实或运行规则；请结合原文复核。" />
    <Card title={data.project.title} extra={<Space><Button onClick={() => void report.refetch()}>刷新报告</Button><Button onClick={markdown}>下载 Markdown</Button></Space>}>
      <p>生成时间：{data.generatedAt.toLocaleString("zh-CN")} · 运行次数：{data.project.current_run_no} · 完整性：{data.project.completeness === "complete" ? "系统标记完整" : "不完整"}</p>
      <p>文档 {data.documents.length} 份；需关注 {attention} 页；事实 {data.facts.length} 条（{unverified} 条未通过精确校验）；未处理提示 {open.length} 条。</p>
      {data.issues.failed_tasks.length > 0 && <p>失败任务：{data.issues.failed_tasks.length} 项</p>}
    </Card>
    <Card title="文档状态"><List dataSource={data.documents} renderItem={(doc) => <List.Item><Link to={`/projects/${id}/documents?document_id=${doc.id}&page=1`}>{doc.title}</Link><span>{status(doc)} · {doc.page_count ?? "未知"} 页 · {doc.pages_needing_attention} 页需关注</span></List.Item>} /></Card>
    <Card title="风险提示与数据不足"><List dataSource={data.flags} locale={{ emptyText: "暂无提示；不代表不存在风险" }} renderItem={(f) => <List.Item><span><Tag color={f.severity === "high" ? "red" : "blue"}>{f.severity}</Tag>{f.rule_id} {f.title} · {f.subject?.name ?? f.object?.name ?? "未指定主体"} · {f.outcome} · {f.review_status}</span><Link to={`/projects/${id}/flags`}>查看与复核</Link></List.Item>} /></Card>
    <Card title="事实类型统计"><p>{Object.entries(counts).map(([kind, count]) => `${FACT_KIND_LABELS[kind as Schemas["FactKind"]] ?? kind}：${count}`).join("；") || "暂无事实"}</p><Link to={`/projects/${id}/facts`}>查看全部事实</Link></Card>
    <Card title="证据摘录（前 30 条）"><Table rowKey="id" pagination={false} dataSource={data.facts.slice(0, 30)} columns={[{ title: "类型", render: (_: unknown, f: Schemas["Fact"]) => FACT_KIND_LABELS[f.kind] ?? f.kind }, { title: "引用", render: (_: unknown, f: Schemas["Fact"]) => <Link to={`/projects/${id}/documents?${new URLSearchParams({ document_id: f.quote.document_id, page: String(f.quote.page_start), quote: f.quote.text })}`}>{f.quote.document_title ?? f.quote.document_id} · 第 {f.quote.page_start} 页：{f.quote.text}</Link> }, { title: "引用校验", dataIndex: "verify_status" }]} /></Card>
    <Link to={`/projects/${id}/exports`}>正式底稿与审批</Link>
  </Space>;
}
