/**
 * Page: facts (architecture.md section 7).
 *
 * Table of extracted facts with kind / verify_status filters. The quote column
 * deep-links into the document page viewer with `document_id`, `page` and
 * `quote` so the cited text is highlighted there.
 */
import { useState } from "react";
import { Card, Radio, Select, Space, Table, Tag, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { ProblemAlert } from "@/components";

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
  trust_or_platform: "信托/平台",
  cornerstone_investor: "基石投资者",
  inquiry_verification: "问询核查",
  alias: "别名",
  contract_term: "合同条款",
  visit_record: "走访记录",
  confirmation: "函证",
  connected_transaction: "港股关连交易",
  control_arrangement: "控制安排",
  underwriter: "承销团",
};

const VERIFY_META: Record<Schemas["VerifyStatus"], { label: string; color: string }> = {
  verified: { label: "已校验", color: "green" },
  verified_fuzzy: { label: "模糊校验", color: "gold" },
  unverified: { label: "未验证", color: "red" },
};

const FACT_KIND_OPTIONS = (Object.keys(FACT_KIND_LABELS) as Schemas["FactKind"][]).map((kind) => ({
  value: kind,
  label: FACT_KIND_LABELS[kind],
}));

const SUMMARY_KEYS = ["name", "position", "ratio", "amount", "year", "share", "relation", "note"];

/** Compact human-readable rendering of the per-kind payload. */
export function summarizePayload(payload: Record<string, unknown>): string {
  const parts: string[] = [];
  for (const key of SUMMARY_KEYS) {
    const value = payload[key];
    if (value === undefined || value === null || value === "") continue;
    if (Array.isArray(value)) parts.push(`${key}=${value.map(String).join("/")}`);
    else if (typeof value === "object") parts.push(`${key}=${JSON.stringify(value)}`);
    else parts.push(`${key}=${String(value)}`);
  }
  if (parts.length > 0) return parts.join(" · ");
  return Object.keys(payload).length === 0 ? "—" : JSON.stringify(payload);
}

function documentLink(projectId: string | undefined, quote: Schemas["Quote"]): string {
  const params = new URLSearchParams();
  params.set("document_id", quote.document_id);
  params.set("page", String(quote.page_start));
  params.set("quote", quote.text);
  return `/projects/${projectId ?? ""}/documents?${params.toString()}`;
}

function VerifyStatusTag({ status }: { status: Schemas["VerifyStatus"] }) {
  const meta = VERIFY_META[status] ?? { label: status, color: "default" };
  return (
    <Tag
      color={meta.color}
      data-testid={status === "unverified" ? "fact-unverified" : "fact-verify-status"}
    >
      {meta.label}
    </Tag>
  );
}

export default function FactsPage() {
  const { id } = useParams<{ id: string }>();
  const [kind, setKind] = useState<Schemas["FactKind"] | undefined>();
  const [verifyStatus, setVerifyStatus] = useState<Schemas["VerifyStatus"] | undefined>();
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(20);

  const facts = useQuery({
    queryKey: ["project-facts", id, kind ?? "all", verifyStatus ?? "all", page, size],
    queryFn: async (): Promise<Schemas["FactPage"]> => {
      if (!id) return { items: [], page, size, total: 0 };
      return unwrap(
        await api.GET("/projects/{project_id}/facts", {
          params: {
            path: { project_id: id },
            query: {
              page,
              size,
              ...(kind ? { kind } : {}),
              ...(verifyStatus ? { verify_status: verifyStatus } : {}),
            },
          },
        }),
      );
    },
    enabled: Boolean(id),
  });

  const columns: ColumnsType<Schemas["Fact"]> = [
    {
      title: "类型",
      dataIndex: "kind",
      key: "kind",
      width: 130,
      render: (value: Schemas["FactKind"]) => <Tag data-testid="fact-kind">{FACT_KIND_LABELS[value] ?? value}</Tag>,
    },
    {
      title: "主体 / 客体",
      key: "entities",
      render: (_, fact) => (
        <Space direction="vertical" size={0}>
          <span data-testid={`fact-subject-${fact.id}`}>{fact.subject?.name ?? "—"}</span>
          <Typography.Text type="secondary">
            → <span data-testid={`fact-object-${fact.id}`}>{fact.object?.name ?? "—"}</span>
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "内容",
      key: "payload",
      render: (_, fact) => (
        <Typography.Text style={{ maxWidth: 320 }} ellipsis={{ tooltip: JSON.stringify(fact.payload) }}>
          {summarizePayload(fact.payload)}
        </Typography.Text>
      ),
    },
    {
      title: "引用",
      key: "quote",
      render: (_, fact) => (
        <Link data-testid={`fact-quote-${fact.id}`} to={documentLink(id, fact.quote)}>
          {fact.quote.document_title ?? "查看原文"} · 第 {fact.quote.page_start}
          {fact.quote.page_end > fact.quote.page_start ? `–${fact.quote.page_end}` : ""} 页
        </Link>
      ),
    },
    {
      title: "校验",
      dataIndex: "verify_status",
      key: "verify_status",
      width: 110,
      render: (value: Schemas["VerifyStatus"]) => <VerifyStatusTag status={value} />,
    },
    {
      title: "其他",
      key: "flags",
      width: 90,
      render: (_, fact) =>
        fact.conflict ? (
          <Tag color="red" data-testid={`fact-conflict-${fact.id}`}>
            冲突
          </Tag>
        ) : null,
    },
  ];

  return (
    <div data-testid="page-facts">
      <Typography.Title level={4}>事实</Typography.Title>
      <Card size="small" style={{ marginBottom: 16 }}>
        <Space size="middle" wrap>
          <Select<Schemas["FactKind"]>
            allowClear
            placeholder="事实类型"
            style={{ width: 200 }}
            value={kind}
            data-testid="fact-kind-filter"
            options={FACT_KIND_OPTIONS}
            onChange={(value) => {
              setKind(value);
              setPage(1);
            }}
          />
          <Radio.Group
            value={verifyStatus ?? "all"}
            data-testid="verify-status-filter"
            onChange={(event) => {
              const value = event.target.value as Schemas["VerifyStatus"] | "all";
              setVerifyStatus(value === "all" ? undefined : value);
              setPage(1);
            }}
          >
            <Radio.Button value="all">全部</Radio.Button>
            <Radio.Button value="verified">已校验</Radio.Button>
            <Radio.Button value="verified_fuzzy">模糊校验</Radio.Button>
            <Radio.Button value="unverified">未验证</Radio.Button>
          </Radio.Group>
        </Space>
      </Card>

      {facts.isError ? (
        <ProblemAlert error={facts.error} />
      ) : (
        <Table<Schemas["Fact"]>
          rowKey="id"
          loading={facts.isPending || facts.isFetching}
          columns={columns}
          dataSource={facts.data?.items ?? []}
          locale={{ emptyText: "暂无事实" }}
          pagination={{
            current: page,
            pageSize: size,
            total: facts.data?.total ?? 0,
            showSizeChanger: true,
            onChange: (nextPage, nextSize) => {
              setPage(nextPage);
              setSize(nextSize);
            },
          }}
        />
      )}
    </div>
  );
}
