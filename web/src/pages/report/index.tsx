import { Alert, Button, Card, List, Space, Spin, Table, Tag, Typography } from "antd";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { loadAllPages } from "@/api/pagination";
import { ProblemAlert } from "@/components";
import { hasMessage, useI18n } from "@/i18n";
import type { MessageKey } from "@/i18n/messages";

/** Source-language fallback for parse statuses outside the contract's known values. */
const DOC_STATUS_KEYS: Record<string, MessageKey> = {
  parsed: "report.doc_status.parsed",
  partial: "report.doc_status.partial",
  pending: "report.doc_status.pending",
  parsing: "report.doc_status.parsing",
  failed: "report.doc_status.failed",
};

/** Fact kinds are owned by the facts domain; resolve their labels without importing that page. */
function factKindKey(kind: string): MessageKey | string {
  const key = `facts.kind.${kind}`;
  return hasMessage(key) ? (key as MessageKey) : kind;
}

/** Live, unapproved project summary. This does not change reviews or create an official export. */
export default function ReportPage() {
  const { t, locale } = useI18n();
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
  if (report.isPending) return <Spin tip={t("report.loading")} />;
  if (!data) return <ProblemAlert error={report.error} />;
  const open = data.flags.filter((f) => f.review_status === "open");
  const attention = data.documents.reduce((n, doc) => n + doc.pages_needing_attention, 0);
  const counts = data.facts.reduce<Record<string, number>>((acc, fact) => { acc[fact.kind] = (acc[fact.kind] ?? 0) + 1; return acc; }, {});
  const unverified = data.facts.filter((fact) => fact.verify_status !== "verified").length;
  const status = (doc: Schemas["ProjectDocument"]) => {
    const key = DOC_STATUS_KEYS[doc.parse_status];
    return key === undefined ? doc.parse_status : t(key);
  };
  const factKindLabel = (kind: Schemas["FactKind"]) => t(factKindKey(kind));
  const generatedAt = data.generatedAt.toLocaleString(locale);
  const markdown = () => {
    const lines = [
      t("report.md.title", { title: data.project.title }),
      "",
      t("report.md.generated", { time: generatedAt, runs: data.project.current_run_no }),
      "",
      t("report.md.disclaimer"),
      "",
      t("report.md.summary", { documents: data.documents.length, attention, facts: data.facts.length, unverified, open: open.length }),
      "",
      t("report.md.documents_heading"),
      ...data.documents.map((d) => t("report.md.document_line", { title: d.title, status: status(d), pages: d.page_count ?? t("report.unknown"), attention: d.pages_needing_attention })),
      "",
      t("report.md.risks_heading"),
      ...data.flags.map((f) => t("report.md.flag_line", { rule: f.rule_id, title: f.title, subject: f.subject?.name ?? f.object?.name ?? t("report.unspecified_subject"), outcome: f.outcome, review_status: f.review_status })),
      "",
      t("report.md.fact_stats_heading"),
      ...Object.entries(counts).map(([kind, count]) => t("report.md.fact_line", { kind: factKindLabel(kind as Schemas["FactKind"]), count })),
      "",
      t("report.md.evidence_heading"),
      ...data.facts.slice(0, 30).map((f) => t("report.md.evidence_line", { kind: factKindLabel(f.kind), verify_status: f.verify_status, document: f.quote.document_title ?? f.quote.document_id, page: f.quote.page_start, text: f.quote.text.replace(/\s+/g, " ") })),
      "",
      t("report.md.footer"),
    ];
    const url = URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/markdown;charset=utf-8" }));
    const a = document.createElement("a"); a.href = url; a.download = t("report.download_filename", { id }); a.click(); URL.revokeObjectURL(url);
  };
  return <Space direction="vertical" size="large" style={{ width: "100%" }}>
    <Typography.Title level={3}>{t("report.title")}</Typography.Title>
    <Alert type="warning" showIcon message={t("report.banner_title")} description={t("report.banner_desc")} />
    <Card title={data.project.title} extra={<Space><Button onClick={() => void report.refetch()}>{t("report.refresh")}</Button><Button onClick={markdown}>{t("report.download_markdown")}</Button></Space>}>
      <p>{t("report.meta", { time: generatedAt, runs: data.project.current_run_no, completeness: t(data.project.completeness === "complete" ? "report.completeness.complete" : "report.completeness.incomplete") })}</p>
      <p>{t("report.summary", { documents: data.documents.length, attention, facts: data.facts.length, unverified, open: open.length })}</p>
      {data.issues.failed_tasks.length > 0 && <p>{t("report.failed_tasks", { count: data.issues.failed_tasks.length })}</p>}
    </Card>
    <Card title={t("report.documents_title")}><List dataSource={data.documents} renderItem={(doc) => <List.Item><Link to={`/projects/${id}/documents?document_id=${doc.id}&page=1`}>{doc.title}</Link><span>{t("report.document_meta", { status: status(doc), pages: doc.page_count ?? t("report.unknown"), attention: doc.pages_needing_attention })}</span></List.Item>} /></Card>
    <Card title={t("report.risks_title")}><List dataSource={data.flags} locale={{ emptyText: t("report.risks_empty") }} renderItem={(f) => <List.Item><span><Tag color={f.severity === "high" ? "red" : "blue"}>{f.severity}</Tag>{f.rule_id} {f.title} · {f.subject?.name ?? f.object?.name ?? t("report.unspecified_subject")} · {f.outcome} · {f.review_status}</span><Link to={`/projects/${id}/flags`}>{t("report.review_link")}</Link></List.Item>} /></Card>
    <Card title={t("report.fact_stats_title")}><p>{Object.entries(counts).map(([kind, count]) => t("report.fact_count", { kind: factKindLabel(kind as Schemas["FactKind"]), count })).join(t("report.list_separator")) || t("report.facts_empty")}</p><Link to={`/projects/${id}/facts`}>{t("report.view_facts")}</Link></Card>
    <Card title={t("report.evidence_title")}><Table rowKey="id" pagination={false} dataSource={data.facts.slice(0, 30)} columns={[{ title: t("report.col.kind"), render: (_: unknown, f: Schemas["Fact"]) => factKindLabel(f.kind) }, { title: t("report.col.quote"), render: (_: unknown, f: Schemas["Fact"]) => <Link to={`/projects/${id}/documents?${new URLSearchParams({ document_id: f.quote.document_id, page: String(f.quote.page_start), quote: f.quote.text })}`}>{t("report.quote_link", { document: f.quote.document_title ?? f.quote.document_id, page: f.quote.page_start, text: f.quote.text })}</Link> }, { title: t("report.col.verify"), dataIndex: "verify_status" }]} /></Card>
    <Link to={`/projects/${id}/exports`}>{t("report.exports_link")}</Link>
  </Space>;
}
