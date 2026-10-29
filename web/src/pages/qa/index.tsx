/**
 * Page: in-project Q&A (spec.md section 16 / US-12).
 *
 * Left: the current user's sessions for this project (optionally scoped to a
 * flag via `?flag_id=`). Right: the conversation. Assistant answers show the
 * rewritten question (collapsed), linked graph entities, the per-sentence
 * citation badges, and a citation list that deep-links to the document page.
 *
 * Contract notes:
 * - `GET/POST /projects/{project_id}/qa/sessions`
 * - `GET/POST /projects/{project_id}/qa/sessions/{session_id}/messages`
 * - `GET /projects/{project_id}/rule-runs/latest` only feeds the empty-state
 *   suggested questions (derived from rule coverage; no extra endpoint).
 */
import { useMemo, useState } from "react";
import type { FormEvent } from "react";
import {
  Alert,
  Button,
  Card,
  Collapse,
  Empty,
  Input,
  List,
  Space,
  Spin,
  Tag,
  Typography,
  theme,
} from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { DegradeBadge, ProblemAlert } from "@/components";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Fixed answer the backend returns (200, not 404) when nothing is verifiable. */
export const NO_EVIDENCE_ANSWER = "在本项目资料中未找到依据";

const FALLBACK_QUESTIONS = [
  "这家客户和发行人是什么关系？",
  "发行人有哪些主要股东和实际控制人？",
  "报告期内有哪些关联交易？",
];

type QaSession = Schemas["QaSession"];
type QaMessage = Schemas["QaMessage"];
type QaCitation = Schemas["QaCitation"];

function problemCode(error: unknown): string | null {
  if (typeof error === "object" && error !== null) {
    const code = (error as { code?: unknown }).code;
    if (typeof code === "string") return code;
  }
  return null;
}

/** Split an answer into displayable sentences while keeping the punctuation. */
export function splitSentences(text: string): string[] {
  const parts = text.match(/[^。！？!?；;\n]+[。！？!?；;]?/g) ?? [];
  const sentences = parts.map((part) => part.trim()).filter((part) => part.length > 0);
  return sentences.length > 0 ? sentences : text.trim().length > 0 ? [text] : [];
}

function normalize(text: string): string {
  return text.replace(/\s+/g, "").replace(/[“”‘’"]/g, "");
}

/**
 * Assign each citation to the first sentence whose text contains its quote, so
 * every cited sentence gets a superscript badge. Citations that cannot be
 * matched (e.g. a model quote spanning sentences) stay in the list only.
 */
export function groupCitationBadges(sentences: string[], citations: QaCitation[]): number[][] {
  const badges: number[][] = sentences.map(() => []);
  citations.forEach((citation, citationIndex) => {
    const quote = normalize(citation.quote);
    if (quote.length === 0) return;
    const sentenceIndex = sentences.findIndex((sentence) => normalize(sentence).includes(quote));
    if (sentenceIndex >= 0) badges[sentenceIndex].push(citationIndex);
  });
  return badges;
}

/** Derive starter questions from the latest rule coverage (no extra endpoint). */
export function suggestedQuestions(run: Schemas["RuleRunSummary"] | undefined): string[] {
  const coverage = run?.coverage ?? [];
  const fromCoverage = coverage.slice(0, 4).map((rule) => `关于「${rule.title}」，本项目资料里有哪些依据？`);
  const merged = [...fromCoverage, ...FALLBACK_QUESTIONS];
  return Array.from(new Set(merged)).slice(0, 6);
}

export function citationPage(citation: QaCitation): string {
  const end = citation.page_end ?? citation.page_start;
  return end > citation.page_start ? `${citation.page_start}–${end}` : String(citation.page_start);
}

/** Deep link required by T45: /projects/:id/documents/:doc/page/:page. */
export function citationHref(projectId: string, citation: QaCitation): string {
  return `/projects/${projectId}/documents/${citation.document_id}/page/${citation.page_start}`;
}

function sessionsKey(projectId: string) {
  return ["qa-sessions", projectId] as const;
}

function messagesKey(projectId: string, sessionId: string) {
  return ["qa-messages", projectId, sessionId] as const;
}

function mergeMessages(current: QaMessage[] | undefined, incoming: QaMessage[]): QaMessage[] {
  const merged = [...(current ?? [])];
  for (const message of incoming) {
    const index = merged.findIndex((item) => item.id === message.id);
    if (index >= 0) merged[index] = message;
    else merged.push(message);
  }
  return merged;
}

function degradeReason(level: number): string | null {
  if (level === 1) return "reranker: 精排服务熔断，已降级为 RRF 融合（L1）";
  if (level >= 2) return `系统当前处于 L${level} 降级`;
  return null;
}

type AskVariables = { question: string; sessionId: string | null };
type AskResult = { sessionId: string; created: QaSession | null; messages: QaMessage[] };

export default function QaPage() {
  const { id } = useParams<{ id: string }>();
  const projectId = id ?? "";
  const validProject = UUID_RE.test(projectId);
  const [searchParams] = useSearchParams();
  const flagId = searchParams.get("flag_id");
  const queryClient = useQueryClient();

  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(() =>
    searchParams.get("session"),
  );
  const [question, setQuestion] = useState("");

  const sessionsQuery = useQuery({
    queryKey: sessionsKey(projectId),
    queryFn: async (): Promise<Schemas["QaSessionPage"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/qa/sessions", {
          params: { path: { project_id: projectId } },
        }),
      ),
    enabled: validProject,
  });

  const sessions = useMemo(() => sessionsQuery.data?.items ?? [], [sessionsQuery.data]);
  const activeSessionId = selectedSessionId ?? sessions[0]?.id ?? null;

  const messagesQuery = useQuery({
    queryKey: messagesKey(projectId, activeSessionId ?? ""),
    queryFn: async (): Promise<QaMessage[]> =>
      unwrap(
        await api.GET("/projects/{project_id}/qa/sessions/{session_id}/messages", {
          params: { path: { project_id: projectId, session_id: activeSessionId ?? "" } },
        }),
      ),
    enabled: validProject && activeSessionId !== null,
  });

  const ruleRunQuery = useQuery({
    queryKey: ["rule-run-latest", projectId],
    queryFn: async (): Promise<Schemas["RuleRunSummary"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/rule-runs/latest", {
          params: { path: { project_id: projectId } },
        }),
      ),
    enabled: validProject,
  });

  const messages = messagesQuery.data ?? [];
  const suggestions = useMemo(() => suggestedQuestions(ruleRunQuery.data), [ruleRunQuery.data]);

  const askMutation = useMutation({
    mutationFn: async ({ question: text, sessionId }: AskVariables): Promise<AskResult> => {
      let targetSession = sessionId;
      let created: QaSession | null = null;

      if (targetSession === null) {
        const body: Schemas["QaSessionCreate"] = { title: text.slice(0, 200) };
        if (flagId !== null) body.flag_id = flagId;
        created = unwrap(
          await api.POST("/projects/{project_id}/qa/sessions", {
            params: { path: { project_id: projectId } },
            body,
          }),
        );
        targetSession = created.id;
      }

      const answerMessages = unwrap(
        await api.POST("/projects/{project_id}/qa/sessions/{session_id}/messages", {
          params: { path: { project_id: projectId, session_id: targetSession } },
          body: { question: text },
        }),
      );

      return { sessionId: targetSession, created, messages: answerMessages };
    },
    onSuccess: (result) => {
      setQuestion("");
      if (result.created !== null) setSelectedSessionId(result.created.id);
      queryClient.setQueryData<QaMessage[]>(
        messagesKey(projectId, result.sessionId),
        (current) => mergeMessages(current, result.messages),
      );
      void queryClient.invalidateQueries({ queryKey: sessionsKey(projectId) });
    },
    onError: () => {
      // A session may have been created before the question failed (e.g. 503);
      // refresh the list so it is not lost from the sidebar.
      void queryClient.invalidateQueries({ queryKey: sessionsKey(projectId) });
    },
  });

  const newSessionMutation = useMutation({
    mutationFn: async (): Promise<QaSession> => {
      const body: Schemas["QaSessionCreate"] = { title: flagId !== null ? "针对核查提示的问答" : "新会话" };
      if (flagId !== null) body.flag_id = flagId;
      return unwrap(
        await api.POST("/projects/{project_id}/qa/sessions", {
          params: { path: { project_id: projectId } },
          body,
        }),
      );
    },
    onSuccess: (session) => {
      setSelectedSessionId(session.id);
      void queryClient.invalidateQueries({ queryKey: sessionsKey(projectId) });
    },
  });

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const text = question.trim();
    if (text === "" || askMutation.isPending) return;
    askMutation.mutate({ question: text, sessionId: activeSessionId });
  };

  const askSuggestion = (text: string) => {
    if (askMutation.isPending) return;
    askMutation.mutate({ question: text, sessionId: activeSessionId });
  };

  if (!validProject) {
    return <Alert data-testid="qa-invalid-project" type="warning" showIcon message="无效的项目 ID" />;
  }

  return (
    <div data-testid="page-qa" style={{ maxWidth: 1400, margin: "0 auto" }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div>
          <Space wrap align="center">
            <Typography.Title level={3} style={{ margin: 0 }}>
              案件内问答
            </Typography.Title>
            {flagId !== null ? (
              <Tag data-testid="qa-flag-context" color="geekblue">
                关联核查提示 {flagId.slice(0, 8)}
              </Tag>
            ) : null}
          </Space>
          <Typography.Paragraph type="secondary" style={{ marginTop: 4, marginBottom: 0 }}>
            只在本项目文档与事实范围内检索；回答中的每条依据都可以跳到原文页码。
          </Typography.Paragraph>
        </div>

        <div style={{ display: "flex", gap: 16, alignItems: "flex-start" }}>
          <Card
            data-testid="qa-session-panel"
            size="small"
            title="会话"
            style={{ width: 300, flex: "0 0 300px" }}
            extra={
              <Button
                data-testid="qa-new-session"
                size="small"
                loading={newSessionMutation.isPending}
                onClick={() => newSessionMutation.mutate()}
              >
                新会话
              </Button>
            }
          >
            {sessionsQuery.isPending ? (
              <div data-testid="qa-sessions-loading">
                <Spin /> <Typography.Text type="secondary">加载会话…</Typography.Text>
              </div>
            ) : null}

            {sessionsQuery.isError ? <ProblemAlert error={sessionsQuery.error} /> : null}

            {newSessionMutation.isError ? <ProblemAlert error={newSessionMutation.error} /> : null}

            {sessionsQuery.isSuccess && sessions.length === 0 ? (
              <Empty
                data-testid="qa-sessions-empty"
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="还没有会话"
              />
            ) : null}

            {sessions.length > 0 ? (
              <List
                data-testid="qa-session-list"
                size="small"
                dataSource={sessions}
                renderItem={(session) => (
                  <List.Item
                    key={session.id}
                    style={{ paddingInline: 0, cursor: "pointer" }}
                    onClick={() => setSelectedSessionId(session.id)}
                  >
                    <div
                      data-testid={`qa-session-${session.id}`}
                      role="button"
                      tabIndex={0}
                      onKeyDown={(event) => {
                        if (event.key === "Enter" || event.key === " ") setSelectedSessionId(session.id);
                      }}
                      style={{
                        width: "100%",
                        fontWeight: session.id === activeSessionId ? 600 : 400,
                      }}
                    >
                      <div>{session.title || "未命名会话"}</div>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {new Date(session.created_at).toLocaleString("zh-CN")}
                        {session.flag_id ? " · 核查提示会话" : ""}
                      </Typography.Text>
                    </div>
                  </List.Item>
                )}
              />
            ) : null}
          </Card>

          <Card data-testid="qa-conversation" size="small" style={{ flex: "1 1 auto", minWidth: 0 }}>
            {messagesQuery.isPending && activeSessionId !== null ? (
              <div data-testid="qa-messages-loading">
                <Spin /> <Typography.Text type="secondary">加载对话…</Typography.Text>
              </div>
            ) : null}

            {messagesQuery.isError ? <ProblemAlert error={messagesQuery.error} /> : null}

            {messages.length > 0 ? (
              <Space direction="vertical" size="middle" style={{ width: "100%" }}>
                {messages.map((message) =>
                  message.role === "user" ? (
                    <UserMessage key={message.id} message={message} />
                  ) : (
                    <AssistantMessage key={message.id} projectId={projectId} message={message} />
                  ),
                )}
              </Space>
            ) : null}

            {messages.length === 0 && (activeSessionId === null || !messagesQuery.isPending) ? (
              <RecommendedQuestions
                suggestions={suggestions}
                loading={ruleRunQuery.isPending}
                disabled={askMutation.isPending}
                hasSession={activeSessionId !== null}
                onPick={askSuggestion}
              />
            ) : null}

            {askMutation.isError ? (
              problemCode(askMutation.error) === "LOCAL_MODEL_UNAVAILABLE" ? (
                <Alert
                  data-testid="qa-local-model-unavailable"
                  type="warning"
                  showIcon
                  style={{ marginTop: 16 }}
                  message="私有资料需要本地模型"
                  description="本项目包含私有资料，只能由本地模型回答；当前本地模型不可用（L4）。请稍后重试，或联系管理员启用本地模型。"
                />
              ) : (
                <div style={{ marginTop: 16 }}>
                  <ProblemAlert error={askMutation.error} />
                </div>
              )
            ) : null}

            <form onSubmit={submit} style={{ marginTop: 16 }}>
              <Space.Compact style={{ width: "100%" }}>
                <Input.TextArea
                  data-testid="qa-question-input"
                  autoSize={{ minRows: 2, maxRows: 5 }}
                  maxLength={2000}
                  placeholder="问一个关于本项目资料的问题，例如：这家客户和发行人是什么关系？"
                  value={question}
                  onChange={(event) => setQuestion(event.target.value)}
                  onPressEnter={(event) => {
                    if (!event.shiftKey) {
                      event.preventDefault();
                      event.currentTarget.form?.requestSubmit();
                    }
                  }}
                />
                <Button
                  data-testid="qa-ask-submit"
                  type="primary"
                  htmlType="submit"
                  loading={askMutation.isPending}
                  disabled={question.trim() === ""}
                >
                  提问
                </Button>
              </Space.Compact>
            </form>
          </Card>
        </div>
      </Space>
    </div>
  );
}

function UserMessage({ message }: { message: QaMessage }) {
  const { token } = theme.useToken();
  return (
    <div data-testid={`qa-message-${message.id}`} style={{ display: "flex", justifyContent: "flex-end" }}>
      <div style={{ maxWidth: "80%", background: token.colorPrimaryBg, borderRadius: 8, padding: "8px 12px" }}>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          我
        </Typography.Text>
        <div style={{ whiteSpace: "pre-wrap" }}>{message.content}</div>
      </div>
    </div>
  );
}

function AssistantMessage({ projectId, message }: { projectId: string; message: QaMessage }) {
  const { token } = theme.useToken();
  const noEvidence = message.content.trim() === NO_EVIDENCE_ANSWER;
  const reason = degradeReason(message.degraded_level);
  const linkedEntities = message.linked_entities ?? [];

  return (
    <div data-testid={`qa-message-${message.id}`} data-role="assistant">
      {message.degraded_level > 0 ? (
        <div data-testid="qa-degrade" style={{ marginBottom: 8 }}>
          <DegradeBadge level={message.degraded_level} reasons={reason === null ? [] : [reason]} />
        </div>
      ) : null}

      {message.rewritten_query ? (
        <div data-testid="qa-rewritten" style={{ marginBottom: 8 }}>
          <Collapse
            size="small"
            items={[
              {
                key: "rewritten",
                label: "改写后的问题",
                children: (
                  <Typography.Paragraph data-testid="qa-rewritten-text" style={{ marginBottom: 0 }}>
                    {message.rewritten_query}
                  </Typography.Paragraph>
                ),
              },
            ]}
          />
        </div>
      ) : null}

      {noEvidence ? (
        <Alert
          data-testid="qa-no-evidence"
          type="info"
          showIcon
          message={NO_EVIDENCE_ANSWER}
          description="本项目资料中没有找到可以逐字校验的依据。可以试试换个问法，例如补充公司全称、时间范围或具体文件类型。"
        />
      ) : (
        <div data-testid="qa-answer-content" style={{
          maxHeight: 480,
          overflowY: "auto",
          whiteSpace: "pre-wrap",
          lineHeight: 1.8,
          background: token.colorBgContainer,
          color: token.colorText,
          border: `1px solid ${token.colorBorderSecondary}`,
          borderRadius: 6,
          padding: 12,
        }}>
          <AnswerBody projectId={projectId} content={message.content} citations={message.citations} />
        </div>
      )}

      {linkedEntities.length > 0 ? (
        <div data-testid="qa-linked-entities" style={{ marginTop: 8 }}>
          <Space size={[8, 4]} wrap>
            <Typography.Text type="secondary">链接到的实体：</Typography.Text>
            {linkedEntities.map((entity) => (
              <Link
                key={entity.id}
                data-testid={`qa-entity-${entity.id}`}
                to={`/projects/${projectId}/graph?entity_id=${entity.id}`}
              >
                {entity.name}
              </Link>
            ))}
          </Space>
        </div>
      ) : null}

      {message.dropped_sentences > 0 ? (
        <Alert
          data-testid="qa-dropped"
          type="warning"
          showIcon
          style={{ marginTop: 8 }}
          message={`有 ${message.dropped_sentences} 句未通过引用校验，未显示`}
          description="这些句子没有找到可逐字核对的原文依据，已从回答中移除。"
        />
      ) : null}

      {message.citations.length > 0 ? (
        <CitationList projectId={projectId} citations={message.citations} />
      ) : null}
    </div>
  );
}

function AnswerBody({
  projectId,
  content,
  citations,
}: {
  projectId: string;
  content: string;
  citations: QaCitation[];
}) {
  const sentences = splitSentences(content);
  if (sentences.length === 0) return <>{content}</>;
  const badges = groupCitationBadges(sentences, citations);

  return (
    <>
      {sentences.map((sentence, sentenceIndex) => (
        <span key={`${sentenceIndex}-${sentence.slice(0, 8)}`}>
          {sentence}
          {badges[sentenceIndex].map((citationIndex) => (
            <sup key={citationIndex} style={{ marginLeft: 2 }}>
              <Link
                data-testid={`qa-citation-badge-${citationIndex}`}
                to={citationHref(projectId, citations[citationIndex])}
                title={`${citations[citationIndex].document_title ?? "文档"} 第 ${citationPage(
                  citations[citationIndex],
                )} 页`}
              >
                [{citationIndex + 1}]
              </Link>
            </sup>
          ))}
        </span>
      ))}
    </>
  );
}

function CitationList({ projectId, citations }: { projectId: string; citations: QaCitation[] }) {
  return (
    <Card
      data-testid="qa-citations"
      size="small"
      title={`引用（${citations.length}）`}
      style={{ marginTop: 12 }}
    >
      <List
        size="small"
        dataSource={citations}
        renderItem={(citation, index) => (
          <List.Item key={`${citation.document_id}-${citation.page_start}-${index}`}>
            <Space direction="vertical" size={2} style={{ width: "100%" }}>
              <Space wrap size={4}>
                <Link data-testid={`qa-citation-${index}`} to={citationHref(projectId, citation)}>
                  [{index + 1}] {citation.document_title ?? "文档"} · 第 {citationPage(citation)} 页
                </Link>
              </Space>
              <Typography.Text type="secondary">“{citation.quote}”</Typography.Text>
            </Space>
          </List.Item>
        )}
      />
    </Card>
  );
}

function RecommendedQuestions({
  suggestions,
  loading,
  disabled,
  hasSession,
  onPick,
}: {
  suggestions: string[];
  loading: boolean;
  disabled: boolean;
  hasSession: boolean;
  onPick: (question: string) => void;
}) {
  return (
    <div data-testid="qa-recommendations">
      <Empty
        image={Empty.PRESENTED_IMAGE_SIMPLE}
        description={hasSession ? "这个会话还没有提问，可以试试这些问题" : "还没有会话，可以从这些问题开始"}
      />
      {loading ? (
        <div data-testid="qa-recommendations-loading">
          <Spin /> <Typography.Text type="secondary">根据规则覆盖率准备推荐问题…</Typography.Text>
        </div>
      ) : (
        <Space direction="vertical" size="small" style={{ width: "100%" }}>
          <Typography.Text type="secondary">推荐问题（来自本项目规则覆盖率）</Typography.Text>
          {suggestions.map((suggestion) => (
            <Button
              key={suggestion}
              data-testid="qa-suggestion"
              block
              style={{ textAlign: "left", height: "auto", whiteSpace: "normal" }}
              disabled={disabled}
              onClick={() => onPick(suggestion)}
            >
              {suggestion}
            </Button>
          ))}
        </Space>
      )}
    </div>
  );
}
