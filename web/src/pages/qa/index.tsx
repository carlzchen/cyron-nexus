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
import { translate, useI18n } from "@/i18n";
import type { MessageKey } from "@/i18n/messages";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * Fixed answer the backend returns (200, not 404) when nothing is verifiable.
 * This is server-owned content and is deliberately not translated: the page
 * compares it with `message.content` to detect the no-evidence answer.
 */
export const NO_EVIDENCE_ANSWER = "在本项目资料中未找到依据";

/** Translator shape accepted by the helpers below (matches `useI18n().t`). */
type Translate = (key: MessageKey, vars?: Record<string, string | number>) => string;

/** zh-CN fallback keeps the exported helpers usable outside a provider. */
const zhTranslate: Translate = (key, vars) => translate("zh-CN", key, vars);

const FALLBACK_QUESTIONS: MessageKey[] = ["qa.fallback_q1", "qa.fallback_q2", "qa.fallback_q3"];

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
export function suggestedQuestions(
  run: Schemas["RuleRunSummary"] | undefined,
  t: Translate = zhTranslate,
): string[] {
  const coverage = run?.coverage ?? [];
  const fromCoverage = coverage.slice(0, 4).map((rule) => t("qa.suggest_from_rule", { title: rule.title }));
  const merged = [...fromCoverage, ...FALLBACK_QUESTIONS.map((key) => t(key))];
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

function degradeReason(level: number, t: Translate): string | null {
  if (level === 1) return t("qa.degrade_reranker");
  if (level >= 2) return t("qa.degrade_level", { level });
  return null;
}

type AskVariables = { question: string; sessionId: string | null };
type AskResult = { sessionId: string; created: QaSession | null; messages: QaMessage[] };

export default function QaPage() {
  const { t, locale } = useI18n();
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
  const suggestions = useMemo(() => suggestedQuestions(ruleRunQuery.data, t), [ruleRunQuery.data, t]);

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
      const body: Schemas["QaSessionCreate"] = {
        title: flagId !== null ? t("qa.session_title_flag") : t("qa.session_title_new"),
      };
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
    return <Alert data-testid="qa-invalid-project" type="warning" showIcon message={t("qa.invalid_project")} />;
  }

  return (
    <div data-testid="page-qa" style={{ maxWidth: 1400, margin: "0 auto" }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div>
          <Space wrap align="center">
            <Typography.Title level={3} style={{ margin: 0 }}>
              {t("qa.title")}
            </Typography.Title>
            {flagId !== null ? (
              <Tag data-testid="qa-flag-context" color="geekblue">
                {t("qa.flag_context", { id: flagId.slice(0, 8) })}
              </Tag>
            ) : null}
          </Space>
          <Typography.Paragraph type="secondary" style={{ marginTop: 4, marginBottom: 0 }}>
            {t("qa.subtitle")}
          </Typography.Paragraph>
        </div>

        <div style={{ display: "flex", gap: 16, alignItems: "flex-start" }}>
          <Card
            data-testid="qa-session-panel"
            size="small"
            title={t("qa.sessions")}
            style={{ width: 300, flex: "0 0 300px" }}
            extra={
              <Button
                data-testid="qa-new-session"
                size="small"
                loading={newSessionMutation.isPending}
                onClick={() => newSessionMutation.mutate()}
              >
                {t("qa.new_session")}
              </Button>
            }
          >
            {sessionsQuery.isPending ? (
              <div data-testid="qa-sessions-loading">
                <Spin /> <Typography.Text type="secondary">{t("qa.sessions_loading")}</Typography.Text>
              </div>
            ) : null}

            {sessionsQuery.isError ? <ProblemAlert error={sessionsQuery.error} /> : null}

            {newSessionMutation.isError ? <ProblemAlert error={newSessionMutation.error} /> : null}

            {sessionsQuery.isSuccess && sessions.length === 0 ? (
              <Empty
                data-testid="qa-sessions-empty"
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={t("qa.sessions_empty")}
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
                      <div>{session.title || t("qa.session_untitled")}</div>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {new Date(session.created_at).toLocaleString(locale)}
                        {session.flag_id ? t("qa.flag_session_suffix") : ""}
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
                <Spin /> <Typography.Text type="secondary">{t("qa.messages_loading")}</Typography.Text>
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
                  message={t("qa.local_model_title")}
                  description={t("qa.local_model_desc")}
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
                  placeholder={t("qa.question_placeholder")}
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
                  {t("qa.ask")}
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
  const { t } = useI18n();
  return (
    <div data-testid={`qa-message-${message.id}`} style={{ display: "flex", justifyContent: "flex-end" }}>
      <div style={{ maxWidth: "80%", background: token.colorPrimaryBg, borderRadius: 8, padding: "8px 12px" }}>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {t("qa.you")}
        </Typography.Text>
        <div style={{ whiteSpace: "pre-wrap" }}>{message.content}</div>
      </div>
    </div>
  );
}

function AssistantMessage({ projectId, message }: { projectId: string; message: QaMessage }) {
  const { token } = theme.useToken();
  const { t } = useI18n();
  const noEvidence = message.content.trim() === NO_EVIDENCE_ANSWER;
  const reason = degradeReason(message.degraded_level, t);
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
                label: t("qa.rewritten_query"),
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
          description={t("qa.no_evidence_desc")}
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
            <Typography.Text type="secondary">{t("qa.linked_entities")}</Typography.Text>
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
          message={t("qa.dropped_sentences", { count: message.dropped_sentences })}
          description={t("qa.dropped_desc")}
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
  const { t } = useI18n();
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
                title={t("qa.citation_tooltip", {
                  title: citations[citationIndex].document_title ?? t("qa.document_fallback"),
                  page: citationPage(citations[citationIndex]),
                })}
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
  const { t } = useI18n();
  return (
    <Card
      data-testid="qa-citations"
      size="small"
      title={t("qa.citations_title", { count: citations.length })}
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
                  {t("qa.citation_item", {
                    index: index + 1,
                    title: citation.document_title ?? t("qa.document_fallback"),
                    page: citationPage(citation),
                  })}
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
  const { t } = useI18n();
  return (
    <div data-testid="qa-recommendations">
      <Empty
        image={Empty.PRESENTED_IMAGE_SIMPLE}
        description={hasSession ? t("qa.recommend_has_session") : t("qa.recommend_no_session")}
      />
      {loading ? (
        <div data-testid="qa-recommendations-loading">
          <Spin /> <Typography.Text type="secondary">{t("qa.recommend_loading")}</Typography.Text>
        </div>
      ) : (
        <Space direction="vertical" size="small" style={{ width: "100%" }}>
          <Typography.Text type="secondary">{t("qa.recommend_title")}</Typography.Text>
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
