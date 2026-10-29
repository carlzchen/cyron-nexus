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
import { useI18n } from "@/i18n";
import type { MessageKey } from "@/i18n/messages";

const FACT_KIND_KEYS: Record<Schemas["FactKind"], MessageKey> = {
  shareholder: "facts.kind.shareholder",
  officer: "facts.kind.officer",
  subsidiary: "facts.kind.subsidiary",
  disclosed_related_party: "facts.kind.disclosed_related_party",
  top_customer: "facts.kind.top_customer",
  top_supplier: "facts.kind.top_supplier",
  related_transaction: "facts.kind.related_transaction",
  concert_party: "facts.kind.concert_party",
  voting_proxy: "facts.kind.voting_proxy",
  trust_or_platform: "facts.kind.trust_or_platform",
  cornerstone_investor: "facts.kind.cornerstone_investor",
  inquiry_verification: "facts.kind.inquiry_verification",
  alias: "facts.kind.alias",
  contract_term: "facts.kind.contract_term",
  visit_record: "facts.kind.visit_record",
  confirmation: "facts.kind.confirmation",
  connected_transaction: "facts.kind.connected_transaction",
  control_arrangement: "facts.kind.control_arrangement",
  underwriter: "facts.kind.underwriter",
};

const VERIFY_KEYS: Record<Schemas["VerifyStatus"], MessageKey> = {
  verified: "facts.verify.verified",
  verified_fuzzy: "facts.verify.verified_fuzzy",
  unverified: "facts.verify.unverified",
};

const VERIFY_COLORS: Record<Schemas["VerifyStatus"], string> = {
  verified: "green",
  verified_fuzzy: "gold",
  unverified: "red",
};

const FACT_KIND_OPTIONS = (Object.keys(FACT_KIND_KEYS) as Schemas["FactKind"][]).map((kind) => ({
  value: kind,
  labelKey: FACT_KIND_KEYS[kind],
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
  const { t } = useI18n();
  return (
    <Tag
      color={VERIFY_COLORS[status] ?? "default"}
      data-testid={status === "unverified" ? "fact-unverified" : "fact-verify-status"}
    >
      {t(VERIFY_KEYS[status] ?? status)}
    </Tag>
  );
}

export default function FactsPage() {
  const { t } = useI18n();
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
      title: t("facts.col.kind"),
      dataIndex: "kind",
      key: "kind",
      width: 130,
      render: (value: Schemas["FactKind"]) => (
        <Tag data-testid="fact-kind">{t(FACT_KIND_KEYS[value] ?? value)}</Tag>
      ),
    },
    {
      title: t("facts.col.entities"),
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
      title: t("facts.col.payload"),
      key: "payload",
      render: (_, fact) => (
        <Typography.Text style={{ maxWidth: 320 }} ellipsis={{ tooltip: JSON.stringify(fact.payload) }}>
          {summarizePayload(fact.payload)}
        </Typography.Text>
      ),
    },
    {
      title: t("facts.col.quote"),
      key: "quote",
      render: (_, fact) => (
        <Link data-testid={`fact-quote-${fact.id}`} to={documentLink(id, fact.quote)}>
          {fact.quote.document_title ?? t("facts.view_source")} ·{" "}
          {fact.quote.page_end > fact.quote.page_start
            ? t("facts.quote_page_range", { start: fact.quote.page_start, end: fact.quote.page_end })
            : t("facts.quote_page", { page: fact.quote.page_start })}
        </Link>
      ),
    },
    {
      title: t("facts.col.verify"),
      dataIndex: "verify_status",
      key: "verify_status",
      width: 110,
      render: (value: Schemas["VerifyStatus"]) => <VerifyStatusTag status={value} />,
    },
    {
      title: t("facts.col.flags"),
      key: "flags",
      width: 90,
      render: (_, fact) =>
        fact.conflict ? (
          <Tag color="red" data-testid={`fact-conflict-${fact.id}`}>
            {t("facts.conflict")}
          </Tag>
        ) : null,
    },
  ];

  return (
    <div data-testid="page-facts">
      <Typography.Title level={4}>{t("facts.title")}</Typography.Title>
      <Card size="small" style={{ marginBottom: 16 }}>
        <Space size="middle" wrap>
          <Select<Schemas["FactKind"]>
            allowClear
            placeholder={t("facts.kind_placeholder")}
            style={{ width: 200 }}
            value={kind}
            data-testid="fact-kind-filter"
            options={FACT_KIND_OPTIONS.map((option) => ({ value: option.value, label: t(option.labelKey) }))}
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
            <Radio.Button value="all">{t("facts.filter.all")}</Radio.Button>
            <Radio.Button value="verified">{t("facts.verify.verified")}</Radio.Button>
            <Radio.Button value="verified_fuzzy">{t("facts.verify.verified_fuzzy")}</Radio.Button>
            <Radio.Button value="unverified">{t("facts.verify.unverified")}</Radio.Button>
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
          locale={{ emptyText: t("facts.empty") }}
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
