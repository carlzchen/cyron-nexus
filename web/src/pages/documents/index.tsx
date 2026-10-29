/**
 * Page: documents (architecture.md section 7).
 *
 * Lists the project documents and opens a page viewer with the parsed text,
 * the page image and highlight for the quote that led here. The facts page
 * deep-links with `?document_id=&page=&quote=` in the same shape.
 */
import { Alert, Button, Card, Col, Empty, List, Row, Skeleton, Space, Tag, Typography, theme } from "antd";
import { useQuery } from "@tanstack/react-query";
import { useParams, useSearchParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { ProblemAlert, StatusTag } from "@/components";
import { useI18n } from "@/i18n";
import type { MessageKey } from "@/i18n/messages";
import { highlightQuote } from "./highlight";

const DOC_TYPE_KEYS: Record<Schemas["DocType"], MessageKey> = {
  prospectus_filing: "documents.doc_type.prospectus_filing",
  prospectus_hearing: "documents.doc_type.prospectus_hearing",
  prospectus_registration: "documents.doc_type.prospectus_registration",
  prospectus_hk: "documents.doc_type.prospectus_hk",
  phip: "documents.doc_type.phip",
  inquiry_letter: "documents.doc_type.inquiry_letter",
  inquiry_response: "documents.doc_type.inquiry_response",
  allotment_result: "documents.doc_type.allotment_result",
  announcement: "documents.doc_type.announcement",
  bank_statement: "documents.doc_type.bank_statement",
  contract: "documents.doc_type.contract",
  visit_record: "documents.doc_type.visit_record",
  confirmation: "documents.doc_type.confirmation",
  other: "documents.doc_type.other",
};

const PAGE_STATUS_KEYS: Record<Schemas["PageStatus"], MessageKey> = {
  ok: "documents.page_status.ok",
  low_confidence: "documents.page_status.low_confidence",
  needs_manual: "documents.page_status.needs_manual",
};

const PAGE_STATUS_COLORS: Record<Schemas["PageStatus"], string> = {
  ok: "green",
  low_confidence: "gold",
  needs_manual: "red",
};

const TEXT_SOURCE_KEYS: Record<Schemas["TextSource"], MessageKey> = {
  text_layer: "documents.text_source.text_layer",
  ocr: "documents.text_source.ocr",
  none: "documents.text_source.none",
};

export default function DocumentsPage() {
  const { t } = useI18n();
  const { id } = useParams<{ id: string }>();
  const [searchParams, setSearchParams] = useSearchParams();

  const documentId = searchParams.get("document_id");
  const parsedPageNo = Number.parseInt(searchParams.get("page") ?? "1", 10);
  const pageNo = Number.isFinite(parsedPageNo) && parsedPageNo >= 1 ? parsedPageNo : 1;
  const quote = searchParams.get("quote");

  const documents = useQuery({
    queryKey: ["project-documents", id],
    queryFn: async (): Promise<Schemas["ProjectDocument"][]> => {
      if (!id) return [];
      return unwrap(
        await api.GET("/projects/{project_id}/documents", {
          params: { path: { project_id: id } },
        }),
      );
    },
    enabled: Boolean(id),
  });

  const selectedDocument = documents.data?.find((doc) => doc.id === documentId) ?? null;

  const openPage = (nextDocumentId: string, nextPage: number) => {
    const next = new URLSearchParams(searchParams);
    next.set("document_id", nextDocumentId);
    next.set("page", String(nextPage));
    setSearchParams(next);
  };

  return (
    <div data-testid="page-documents">
      <Typography.Title level={4}>{t("documents.title")}</Typography.Title>
      <Row gutter={16}>
        <Col xs={24} lg={8}>
          <Card title={t("documents.list_title")} size="small">
            {documents.isPending ? (
              <Skeleton active paragraph={{ rows: 4 }} />
            ) : documents.isError ? (
              <ProblemAlert error={documents.error} />
            ) : (
              <List
                dataSource={documents.data ?? []}
                locale={{ emptyText: <Empty description={t("documents.empty")} /> }}
                renderItem={(doc) => (
                  <List.Item
                    key={doc.id}
                    data-testid={`document-item-${doc.id}`}
                    actions={[
                      <Button
                        key="open"
                        type="link"
                        size="small"
                        data-testid={`open-document-${doc.id}`}
                        onClick={() => openPage(doc.id, 1)}
                      >
                        {t("documents.open")}
                      </Button>,
                    ]}
                  >
                    <List.Item.Meta
                      title={doc.title}
                      description={
                        <Space size={[4, 4]} wrap>
                          <Tag>{t(DOC_TYPE_KEYS[doc.doc_type] ?? doc.doc_type)}</Tag>
                          {doc.published_at ? (
                            <Typography.Text type="secondary">{doc.published_at}</Typography.Text>
                          ) : null}
                          {doc.page_count ? (
                            <Typography.Text type="secondary">
                              {t("documents.page_count", { count: doc.page_count })}
                            </Typography.Text>
                          ) : null}
                          <StatusTag status={doc.parse_status} />
                          {doc.pages_needing_attention > 0 ? (
                            <Tag color="warning" data-testid={`pages-attention-${doc.id}`}>
                              {t("documents.pages_attention", { count: doc.pages_needing_attention })}
                            </Tag>
                          ) : null}
                          {doc.is_synthetic ? <Tag color="blue">{t("documents.synthetic")}</Tag> : null}
                        </Space>
                      }
                    />
                  </List.Item>
                )}
              />
            )}
          </Card>
        </Col>
        <Col xs={24} lg={16}>
          {documentId ? (
            <PageViewer
              projectId={id ?? ""}
              documentId={documentId}
              pageNo={pageNo}
              quote={quote}
              doc={selectedDocument}
              onPageChange={(nextPage) => openPage(documentId, nextPage)}
            />
          ) : (
            <Card size="small">
              <div data-testid="page-viewer-empty">
                <Empty description={t("documents.viewer_empty")} />
              </div>
            </Card>
          )}
        </Col>
      </Row>
    </div>
  );
}

function PageViewer({
  projectId,
  documentId,
  pageNo,
  quote,
  doc,
  onPageChange,
}: {
  projectId: string;
  documentId: string;
  pageNo: number;
  quote: string | null;
  doc: Schemas["ProjectDocument"] | null;
  onPageChange: (pageNo: number) => void;
}) {
  const { t } = useI18n();
  const { token } = theme.useToken();
  const page = useQuery({
    queryKey: ["document-page", projectId, documentId, pageNo],
    queryFn: async (): Promise<Schemas["Page"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/documents/{document_id}/pages/{page_no}", {
          params: { path: { project_id: projectId, document_id: documentId, page_no: pageNo } },
        }),
      ),
    enabled: projectId.length > 0 && documentId.length > 0 && pageNo >= 1,
  });

  const segments = highlightQuote(page.data?.text ?? "", quote);
  const totalPages = doc?.page_count ?? null;

  return (
    <Card
      size="small"
      title={doc?.title ?? t("documents.viewer_title")}
      extra={
        <Space size="small">
          <Button size="small" data-testid="prev-page" disabled={pageNo <= 1} onClick={() => onPageChange(pageNo - 1)}>
            {t("documents.prev_page")}
          </Button>
          <Typography.Text data-testid="page-indicator">
            {totalPages
              ? t("documents.page_indicator_total", { page: pageNo, total: totalPages })
              : t("documents.page_indicator", { page: pageNo })}
          </Typography.Text>
          <Button
            size="small"
            data-testid="next-page"
            disabled={totalPages !== null && pageNo >= totalPages}
            onClick={() => onPageChange(pageNo + 1)}
          >
            {t("documents.next_page")}
          </Button>
        </Space>
      }
    >
      {page.isPending ? (
        <Skeleton active paragraph={{ rows: 6 }} />
      ) : page.isError ? (
        <ProblemAlert error={page.error} />
      ) : page.data ? (
        <>
          <Space size={[8, 8]} wrap style={{ marginBottom: 12 }}>
            <Typography.Text>{t("documents.page_indicator", { page: page.data.page_no })}</Typography.Text>
            {page.data.printed_page_no ? (
              <Tag>{t("documents.printed_page_no", { value: page.data.printed_page_no })}</Tag>
            ) : null}
            <Tag color={PAGE_STATUS_COLORS[page.data.status]} data-testid="page-status">
              {t(PAGE_STATUS_KEYS[page.data.status] ?? page.data.status)}
            </Tag>
            <Tag>{page.data.parser}</Tag>
            <Tag>{t(TEXT_SOURCE_KEYS[page.data.text_source] ?? page.data.text_source)}</Tag>
            {page.data.ocr_confidence ? (
              <Tag>{t("documents.ocr_confidence", { value: page.data.ocr_confidence })}</Tag>
            ) : null}
          </Space>

          {page.data.status === "needs_manual" ? (
            <Alert
              data-testid="needs-manual-alert"
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message={t("documents.needs_manual_title")}
              description={t("documents.needs_manual_description")}
            />
          ) : null}

          <Typography.Paragraph
            data-testid="page-text"
            style={{
              whiteSpace: "pre-wrap",
              background: token.colorBgContainer,
              color: token.colorText,
              padding: 12,
              border: `1px solid ${token.colorBorderSecondary}`,
              borderRadius: 6,
              marginBottom: 16,
            }}
          >
            {segments.length > 0 ? (
              segments.map((segment, index) =>
                segment.highlighted ? (
                  <mark key={index} data-testid="quote-highlight" style={{ background: token.colorWarningBg, color: token.colorText, padding: 0 }}>
                    {segment.text}
                  </mark>
                ) : (
                  <span key={index}>{segment.text}</span>
                ),
              )
            ) : (
              <Typography.Text type="secondary">{t("documents.no_text")}</Typography.Text>
            )}
          </Typography.Paragraph>

          {page.data.image_url ? (
            <div data-testid="page-image-wrap">
              <Typography.Text type="secondary">{t("documents.image_label")}</Typography.Text>
              <img
                data-testid="page-image"
                src={page.data.image_url}
                alt={t("documents.image_alt", { page: page.data.page_no })}
                style={{
                  display: "block",
                  maxWidth: "100%",
                  marginTop: 8,
                  border: `1px solid ${token.colorBorderSecondary}`,
                }}
              />
            </div>
          ) : null}
        </>
      ) : null}
    </Card>
  );
}
