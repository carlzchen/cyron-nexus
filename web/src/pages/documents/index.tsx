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
import { highlightQuote } from "./highlight";

const DOC_TYPE_LABELS: Record<Schemas["DocType"], string> = {
  prospectus_filing: "招股说明书（申报稿）",
  prospectus_hearing: "招股说明书（上会稿）",
  prospectus_registration: "招股说明书（注册稿）",
  prospectus_hk: "港股招股书",
  phip: "聆讯后资料集",
  inquiry_letter: "问询函",
  inquiry_response: "问询回复",
  allotment_result: "配售结果",
  announcement: "公告",
  bank_statement: "银行流水",
  contract: "合同",
  visit_record: "走访记录",
  confirmation: "函证",
  other: "其他",
};

const PAGE_STATUS_LABELS: Record<Schemas["PageStatus"], string> = {
  ok: "正常",
  low_confidence: "低置信度",
  needs_manual: "需人工处理",
};

const PAGE_STATUS_COLORS: Record<Schemas["PageStatus"], string> = {
  ok: "green",
  low_confidence: "gold",
  needs_manual: "red",
};

const TEXT_SOURCE_LABELS: Record<Schemas["TextSource"], string> = {
  text_layer: "文本层",
  ocr: "OCR",
  none: "无文本",
};

export default function DocumentsPage() {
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
      <Typography.Title level={4}>文档</Typography.Title>
      <Row gutter={16}>
        <Col xs={24} lg={8}>
          <Card title="文档列表" size="small">
            {documents.isPending ? (
              <Skeleton active paragraph={{ rows: 4 }} />
            ) : documents.isError ? (
              <ProblemAlert error={documents.error} />
            ) : (
              <List
                dataSource={documents.data ?? []}
                locale={{ emptyText: <Empty description="暂无文档" /> }}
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
                        查看
                      </Button>,
                    ]}
                  >
                    <List.Item.Meta
                      title={doc.title}
                      description={
                        <Space size={[4, 4]} wrap>
                          <Tag>{DOC_TYPE_LABELS[doc.doc_type] ?? doc.doc_type}</Tag>
                          {doc.published_at ? (
                            <Typography.Text type="secondary">{doc.published_at}</Typography.Text>
                          ) : null}
                          {doc.page_count ? (
                            <Typography.Text type="secondary">{doc.page_count} 页</Typography.Text>
                          ) : null}
                          <StatusTag status={doc.parse_status} />
                          {doc.pages_needing_attention > 0 ? (
                            <Tag color="warning" data-testid={`pages-attention-${doc.id}`}>
                              {doc.pages_needing_attention} 页需处理
                            </Tag>
                          ) : null}
                          {doc.is_synthetic ? <Tag color="blue">合成样本</Tag> : null}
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
                <Empty description="从左侧文档列表选择一页查看" />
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
      title={doc?.title ?? "页面查看器"}
      extra={
        <Space size="small">
          <Button size="small" data-testid="prev-page" disabled={pageNo <= 1} onClick={() => onPageChange(pageNo - 1)}>
            上一页
          </Button>
          <Typography.Text data-testid="page-indicator">
            第 {pageNo} 页{totalPages ? ` / ${totalPages}` : ""}
          </Typography.Text>
          <Button
            size="small"
            data-testid="next-page"
            disabled={totalPages !== null && pageNo >= totalPages}
            onClick={() => onPageChange(pageNo + 1)}
          >
            下一页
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
            <Typography.Text>第 {page.data.page_no} 页</Typography.Text>
            {page.data.printed_page_no ? <Tag>印刷页码 {page.data.printed_page_no}</Tag> : null}
            <Tag color={PAGE_STATUS_COLORS[page.data.status]} data-testid="page-status">
              {PAGE_STATUS_LABELS[page.data.status] ?? page.data.status}
            </Tag>
            <Tag>{page.data.parser}</Tag>
            <Tag>{TEXT_SOURCE_LABELS[page.data.text_source] ?? page.data.text_source}</Tag>
            {page.data.ocr_confidence ? <Tag>OCR 置信度 {page.data.ocr_confidence}</Tag> : null}
          </Space>

          {page.data.status === "needs_manual" ? (
            <Alert
              data-testid="needs-manual-alert"
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message="该页需要人工处理"
              description="解析器未能可靠识别本页内容，请对照页面图像人工核对后再使用本页事实。"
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
              <Typography.Text type="secondary">本页没有可提取的文本</Typography.Text>
            )}
          </Typography.Paragraph>

          {page.data.image_url ? (
            <div data-testid="page-image-wrap">
              <Typography.Text type="secondary">页面图像</Typography.Text>
              <img
                data-testid="page-image"
                src={page.data.image_url}
                alt={`第 ${page.data.page_no} 页图像`}
                style={{ display: "block", maxWidth: "100%", marginTop: 8, border: "1px solid #f0f0f0" }}
              />
            </div>
          ) : null}
        </>
      ) : null}
    </Card>
  );
}
