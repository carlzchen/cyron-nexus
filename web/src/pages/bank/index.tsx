import { useMemo, useState } from "react";
import type { CSSProperties, FormEvent } from "react";
import { Alert, Button, Card, Drawer, Empty, Input, List, Space, Spin, Table, Tag, Typography, theme } from "antd";
import type { TableProps } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { ProblemAlert } from "@/components";
import { useI18n } from "@/i18n";
import type { MessageKey } from "@/i18n/messages";
import {
  DIRECTION_LABELS,
  IMPORT_STATUS_META,
  MAPPING_FIELDS,
  buildMapping,
  counterpartyLabel,
  formatAccount,
  formatAmount,
  formatTxnAt,
  lastFour,
  missingRequiredMapping,
  problemCode,
  type Translate,
} from "./format";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const PAGE_SIZE = 20;

const FIELD_INPUT_STYLE: CSSProperties = {
  display: "block",
  width: "100%",
  marginTop: 4,
  padding: "4px 8px",
};

/** Table columns are built per render so their headers follow the display language. */
function transactionColumns(t: Translate): TableProps<Schemas["BankTransaction"]>["columns"] {
  return [
    {
      title: t("bank.col_account"),
      dataIndex: "account_last4",
      render: (value: string, record) => (
        <span data-testid={`txn-account-${record.id}`}>{formatAccount(value, t)}</span>
      ),
    },
    {
      title: t("bank.col_date"),
      dataIndex: "txn_at",
      render: (value: string, record) => <span data-testid={`txn-date-${record.id}`}>{formatTxnAt(value)}</span>,
    },
    {
      title: t("bank.col_direction"),
      dataIndex: "direction",
      render: (value: Schemas["BankTransaction"]["direction"]) => (
        <Tag color={value === "in" ? "green" : "red"}>{t(DIRECTION_LABELS[value])}</Tag>
      ),
    },
    {
      title: t("bank.col_amount"),
      dataIndex: "amount",
      align: "right",
      render: (value: string, record) => (
        <span data-testid={`txn-amount-${record.id}`}>
          {formatAmount(value)} {record.currency}
        </span>
      ),
    },
    {
      title: t("bank.col_balance"),
      dataIndex: "balance",
      align: "right",
      render: (value: string | null | undefined, record) => (
        <Space size={4} wrap>
          <span data-testid={`txn-balance-${record.id}`}>
            {value === null || value === undefined ? "—" : formatAmount(value)}
          </span>
          {!record.balance_ok ? (
            <Tag data-testid={`balance-break-${record.id}`} color="error">
              {t("bank.balance_break")}
            </Tag>
          ) : null}
        </Space>
      ),
    },
    {
      title: t("bank.col_counterparty"),
      key: "counterparty",
      render: (_value, record) => (
        <span data-testid={`txn-counterparty-${record.id}`}>{counterpartyLabel(record, t)}</span>
      ),
    },
    {
      title: t("bank.col_summary"),
      dataIndex: "summary",
      render: (value: string | null | undefined) => value ?? "—",
    },
    {
      title: t("bank.col_source_row"),
      dataIndex: "source_row",
      render: (value: number, record) => (
        <span data-testid={`txn-source-row-${record.id}`}>{t("bank.source_row", { row: value })}</span>
      ),
    },
  ];
}

/** Bank statement imports, column-mapping confirmation and unified transactions. */
export default function BankPage() {
  const { token } = theme.useToken();
  const { t } = useI18n();
  const { id } = useParams<{ id: string }>();
  const projectId = id ?? "";
  const validProject = UUID_RE.test(projectId);
  const [confirmImport, setConfirmImport] = useState<Schemas["BankImport"] | null>(null);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const [page, setPage] = useState(1);

  const importsQuery = useQuery({
    queryKey: ["bank-imports", projectId],
    queryFn: async (): Promise<Schemas["BankImportPage"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/bank/imports", {
          params: { path: { project_id: projectId } },
        }),
      ),
    enabled: validProject,
  });

  const transactionsQuery = useQuery({
    queryKey: ["bank-transactions", projectId, page],
    queryFn: async (): Promise<Schemas["BankTransactionPage"]> =>
      unwrap(
        await api.GET("/projects/{project_id}/bank/transactions", {
          params: { path: { project_id: projectId }, query: { page, size: PAGE_SIZE } },
        }),
      ),
    enabled: validProject,
  });

  const imports = importsQuery.data?.items ?? [];
  const transactions = transactionsQuery.data?.items ?? [];
  const balanceBreaks = transactions.filter((txn) => !txn.balance_ok).length;

  const openConfirm = (item: Schemas["BankImport"]) => {
    setSuccessMessage(null);
    setConfirmImport(item);
  };

  return (
    <div data-testid="page-bank" style={{ maxWidth: 1280, margin: "0 auto" }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div>
          <Typography.Title level={3} style={{ marginBottom: 4 }}>
            {t("bank.title")}
          </Typography.Title>
          <Typography.Text type="secondary">{t("bank.subtitle")}</Typography.Text>
        </div>

        {!validProject ? (
          <Alert data-testid="bank-invalid-project" type="warning" showIcon message={t("bank.invalid_project")} />
        ) : null}

        {successMessage !== null ? (
          <Alert data-testid="bank-confirm-success" type="success" showIcon message={successMessage} />
        ) : null}

        {validProject && importsQuery.isPending ? (
          <div data-testid="bank-imports-loading">
            <Spin /> <Typography.Text type="secondary">{t("bank.imports_loading")}</Typography.Text>
          </div>
        ) : null}

        {validProject && importsQuery.isError ? <ProblemAlert error={importsQuery.error} /> : null}

        {validProject && importsQuery.isSuccess ? (
          <Card
            data-testid="bank-imports"
            size="small"
            title={t("bank.imports_title", { count: imports.length })}
          >
            {imports.length === 0 ? (
              <Empty data-testid="bank-imports-empty" description={t("bank.imports_empty")} />
            ) : (
              <List
                dataSource={imports}
                renderItem={(item) => (
                  <List.Item>
                    <ImportRow item={item} onConfirm={() => openConfirm(item)} />
                  </List.Item>
                )}
              />
            )}
          </Card>
        ) : null}

        {validProject ? (
          <Card
            data-testid="bank-transactions"
            size="small"
            title={t("bank.transactions_title")}
            extra={
              transactionsQuery.data ? (
                <Typography.Text data-testid="bank-tx-total" type="secondary">
                  {t("bank.tx_total", { total: transactionsQuery.data.total })}
                </Typography.Text>
              ) : null
            }
          >
            {transactionsQuery.isPending ? (
              <div data-testid="bank-transactions-loading">
                <Spin /> <Typography.Text type="secondary">{t("bank.transactions_loading")}</Typography.Text>
              </div>
            ) : null}

            {transactionsQuery.isError ? <ProblemAlert error={transactionsQuery.error} /> : null}

            {transactionsQuery.isSuccess ? (
              <Space direction="vertical" size="middle" style={{ width: "100%" }}>
                {balanceBreaks > 0 ? (
                  <Alert
                    data-testid="bank-balance-break-summary"
                    type="warning"
                    showIcon
                    message={t("bank.balance_break_summary", { count: balanceBreaks })}
                  />
                ) : null}

                <Table<Schemas["BankTransaction"]>
                  rowKey="id"
                  size="small"
                  dataSource={transactions}
                  columns={transactionColumns(t)}
                  rowClassName={(record) => (record.balance_ok ? "bank-row" : "bank-row bank-row-balance-break")}
                  onRow={(record) => ({
                    style: record.balance_ok ? undefined : { background: token.colorErrorBg },
                  })}
                  locale={{ emptyText: <span data-testid="bank-tx-empty">{t("bank.tx_empty")}</span> }}
                  pagination={{
                    current: page,
                    pageSize: PAGE_SIZE,
                    total: transactionsQuery.data.total,
                    showSizeChanger: false,
                    onChange: (nextPage) => setPage(nextPage),
                  }}
                />
              </Space>
            ) : null}
          </Card>
        ) : null}
      </Space>

      {confirmImport !== null ? (
        <ConfirmDrawer
          projectId={projectId}
          bankImport={confirmImport}
          onClose={() => setConfirmImport(null)}
          onConfirmed={(updated) => {
            setConfirmImport(null);
            setSuccessMessage(
              t("bank.confirm_success", { rows: updated.row_count, breaks: updated.balance_breaks }),
            );
          }}
        />
      ) : null}
    </div>
  );
}

function ImportRow({ item, onConfirm }: { item: Schemas["BankImport"]; onConfirm: () => void }) {
  const { t } = useI18n();
  const meta = IMPORT_STATUS_META[item.status];
  const canConfirm = item.status === "proposed" || item.status === "confirmed";

  return (
    <div data-testid={`bank-import-${item.id}`} style={{ width: "100%" }}>
      <Space direction="vertical" size={4} style={{ width: "100%" }}>
        <Space wrap size={8}>
          <Tag data-testid={`import-status-${item.id}`} color={meta.color}>
            {t(meta.labelKey)}
          </Tag>
          <Typography.Text strong>{item.document_title ?? t("bank.import_untitled")}</Typography.Text>
          {item.account_last4 ? (
            <Typography.Text type="secondary">{formatAccount(item.account_last4, t)}</Typography.Text>
          ) : null}
          {item.mapping_bank_code ? <Tag>{item.mapping_bank_code}</Tag> : null}
          {item.status === "proposed" ? <Tag>{t("bank.unknown_format")}</Tag> : null}
        </Space>

        {item.status === "imported" ? (
          <Space wrap size="large">
            <Typography.Text data-testid={`import-row-count-${item.id}`}>
              {t("bank.row_count", { count: item.row_count })}
            </Typography.Text>
            <Typography.Text data-testid={`import-balance-breaks-${item.id}`}>
              {t("bank.balance_breaks", { count: item.balance_breaks })}
            </Typography.Text>
          </Space>
        ) : null}

        {item.status === "failed" ? (
          <Alert
            data-testid={`import-error-${item.id}`}
            type="error"
            showIcon
            message={t("bank.import_failed", { error: item.error ?? t("bank.import_unknown_error") })}
          />
        ) : null}

        {item.status === "confirmed" ? (
          <Typography.Text type="secondary">{t("bank.mapping_confirmed_waiting")}</Typography.Text>
        ) : null}

        {canConfirm ? (
          <Button data-testid={`bank-confirm-open-${item.id}`} type="primary" onClick={onConfirm}>
            {item.status === "proposed" ? t("bank.confirm_mapping") : t("bank.continue_import")}
          </Button>
        ) : null}
      </Space>
    </div>
  );
}

function ConfirmDrawer({
  projectId,
  bankImport,
  onClose,
  onConfirmed,
}: {
  projectId: string;
  bankImport: Schemas["BankImport"];
  onClose: () => void;
  onConfirmed: (updated: Schemas["BankImport"]) => void;
}) {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const proposed = bankImport.proposed_mapping ?? null;
  // A known bank format may submit mapping_id; unknown formats must confirm
  // the LLM-suggested proposed_mapping column by column.
  const knownMapping = proposed === null && bankImport.mapping_id !== null && bankImport.mapping_id !== undefined;

  const [columns, setColumns] = useState<Record<string, string>>(() => ({ ...(proposed?.columns ?? {}) }));
  const [debit, setDebit] = useState(proposed?.debit_credit?.debit ?? "");
  const [credit, setCredit] = useState(proposed?.debit_credit?.credit ?? "");
  const [holderName, setHolderName] = useState("");
  const [bankName, setBankName] = useState("");
  const [accountNo, setAccountNo] = useState("");
  const [accountType, setAccountType] = useState<"corporate" | "personal">("corporate");
  const [currency, setCurrency] = useState("CNY");

  const datalistId = `bank-column-options-${bankImport.id}`;
  const sourceColumns = useMemo(() => {
    const values = new Set<string>();
    for (const value of Object.values(proposed?.columns ?? {})) {
      if (value !== "") values.add(value);
    }
    for (const value of Object.values(columns)) {
      if (value !== "") values.add(value);
    }
    if (proposed?.debit_credit?.debit) values.add(proposed.debit_credit.debit);
    if (proposed?.debit_credit?.credit) values.add(proposed.debit_credit.credit);
    return Array.from(values).sort((left, right) => left.localeCompare(right, "zh"));
  }, [proposed, columns]);

  const missingFields = useMemo(
    () => (knownMapping ? [] : missingRequiredMapping(columns, { debit, credit })),
    [columns, debit, credit, knownMapping],
  );

  const accountMissing = useMemo(() => {
    const missing: MessageKey[] = [];
    if (holderName.trim() === "") missing.push("bank.account_holder_missing");
    if (bankName.trim() === "") missing.push("bank.account_bank_missing");
    if (accountNo.trim() === "") missing.push("bank.account_no_missing");
    else if (accountNo.trim().length < 4) missing.push("bank.account_no_too_short");
    if (!/^[A-Z]{3}$/.test(currency.trim())) missing.push("bank.currency_invalid");
    return missing;
  }, [holderName, bankName, accountNo, currency]);

  const joinFields = (keys: MessageKey[]) => keys.map((key) => t(key)).join(t("bank.list_separator"));

  const last4 = lastFour(accountNo);
  const submitDisabled = missingFields.length > 0 || accountMissing.length > 0;

  const mutation = useMutation({
    mutationFn: async (body: Schemas["BankImportConfirm"]): Promise<Schemas["BankImport"]> =>
      unwrap(
        await api.POST("/projects/{project_id}/bank/imports/{import_id}:confirm", {
          params: { path: { project_id: projectId, import_id: bankImport.id } },
          body,
        }),
      ),
    onSuccess: async (updated) => {
      queryClient.setQueryData<Schemas["BankImportPage"]>(["bank-imports", projectId], (previous) => {
        if (previous === undefined) return previous;
        return {
          ...previous,
          items: previous.items.map((item) => (item.id === updated.id ? updated : item)),
        };
      });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["bank-imports", projectId] }),
        queryClient.invalidateQueries({ queryKey: ["bank-transactions", projectId] }),
      ]);
      onConfirmed(updated);
    },
  });

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (submitDisabled) return;

    const account: Schemas["BankImportConfirm"]["account"] = {
      holder_name: holderName.trim(),
      bank_name: bankName.trim(),
      account_no: accountNo.trim(),
      account_type: accountType,
      currency: currency.trim(),
    };

    const body: Schemas["BankImportConfirm"] = knownMapping
      ? { mapping_id: bankImport.mapping_id as string, account }
      : {
          proposed_mapping: buildMapping(proposed, columns, { debit, credit }),
          account,
        };

    mutation.mutate(body);
  };

  return (
    <Drawer
      open
      width={760}
      onClose={onClose}
      title={t("bank.drawer_title", { name: bankImport.document_title ?? bankImport.id.slice(0, 8) })}
      data-testid="bank-confirm-drawer"
    >
      <form onSubmit={submit}>
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          {knownMapping ? (
            <Alert
              data-testid="bank-known-mapping"
              type="info"
              showIcon
              message={
                bankImport.mapping_bank_code
                  ? t("bank.known_mapping_with_code", { code: bankImport.mapping_bank_code })
                  : t("bank.known_mapping")
              }
            />
          ) : (
            <section>
              <Typography.Title level={5} style={{ marginTop: 0 }}>
                {t("bank.mapping_title")}
              </Typography.Title>
              <Typography.Paragraph type="secondary" style={{ marginBottom: 8 }}>
                {t("bank.mapping_hint")} {t("bank.mapping_header_row", { row: proposed?.header_row ?? 1 })}
              </Typography.Paragraph>

              <Space direction="vertical" size="small" style={{ width: "100%" }}>
                {MAPPING_FIELDS.map((field) => (
                  <label key={field.key} data-testid={`mapping-field-${field.key}`} style={{ display: "block" }}>
                    <span>
                      {t(field.labelKey)}
                      {field.required ? <span style={{ color: "#cf1322" }}> *</span> : null}
                    </span>
                    <input
                      data-testid={`mapping-input-${field.key}`}
                      list={datalistId}
                      value={columns[field.key] ?? ""}
                      placeholder={t("bank.column_placeholder")}
                      onChange={(event) =>
                        setColumns((previous) => ({ ...previous, [field.key]: event.target.value }))
                      }
                      style={FIELD_INPUT_STYLE}
                    />
                  </label>
                ))}

                <datalist id={datalistId}>
                  {sourceColumns.map((column) => (
                    <option key={column} value={column} />
                  ))}
                </datalist>

                <Space size="middle" style={{ width: "100%" }}>
                  <label style={{ display: "block", flex: 1 }}>
                    <span>{t("bank.debit_column")}</span>
                    <input
                      data-testid="mapping-input-debit"
                      list={datalistId}
                      value={debit}
                      placeholder={t("bank.debit_credit_placeholder")}
                      onChange={(event) => setDebit(event.target.value)}
                      style={FIELD_INPUT_STYLE}
                    />
                  </label>
                  <label style={{ display: "block", flex: 1 }}>
                    <span>{t("bank.credit_column")}</span>
                    <input
                      data-testid="mapping-input-credit"
                      list={datalistId}
                      value={credit}
                      placeholder={t("bank.debit_credit_placeholder")}
                      onChange={(event) => setCredit(event.target.value)}
                      style={FIELD_INPUT_STYLE}
                    />
                  </label>
                </Space>
              </Space>

              {missingFields.length > 0 ? (
                <Alert
                  data-testid="bank-mapping-missing"
                  style={{ marginTop: 12 }}
                  type="warning"
                  showIcon
                  message={t("bank.mapping_missing", { fields: joinFields(missingFields) })}
                />
              ) : null}
            </section>
          )}

          <section>
            <Typography.Title level={5} style={{ marginTop: 0 }}>
              {t("bank.account_title")}
            </Typography.Title>
            <Typography.Paragraph type="secondary" style={{ marginBottom: 8 }}>
              {t("bank.account_hint")}
            </Typography.Paragraph>

            <Space direction="vertical" size="small" style={{ width: "100%" }}>
              <label style={{ display: "block" }}>
                <span>{t("bank.account_holder_label")}</span>
                <Input
                  data-testid="bank-account-holder"
                  value={holderName}
                  onChange={(event) => setHolderName(event.target.value)}
                />
              </label>
              <label style={{ display: "block" }}>
                <span>{t("bank.account_bank_label")}</span>
                <Input
                  data-testid="bank-account-bank"
                  value={bankName}
                  onChange={(event) => setBankName(event.target.value)}
                />
              </label>
              <label style={{ display: "block" }}>
                <span>{t("bank.account_no_label")}</span>
                <Input
                  data-testid="bank-account-no"
                  value={accountNo}
                  inputMode="numeric"
                  onChange={(event) => setAccountNo(event.target.value)}
                />
              </label>
              <Typography.Text data-testid="bank-account-last4" type="secondary">
                {last4 === "" ? t("bank.account_last4_empty") : t("bank.account_last4_echo", { last4 })}
              </Typography.Text>

              <Space size="middle" style={{ width: "100%" }}>
                <label style={{ display: "block" }}>
                  <span>{t("bank.account_type_label")}</span>
                  <select
                    data-testid="bank-account-type"
                    value={accountType}
                    onChange={(event) => setAccountType(event.target.value as "corporate" | "personal")}
                    style={FIELD_INPUT_STYLE}
                  >
                    <option value="corporate">{t("bank.account_type_corporate")}</option>
                    <option value="personal">{t("bank.account_type_personal")}</option>
                  </select>
                </label>
                <label style={{ display: "block" }}>
                  <span>{t("bank.currency_label")}</span>
                  <Input
                    data-testid="bank-account-currency"
                    value={currency}
                    onChange={(event) => setCurrency(event.target.value.toUpperCase())}
                  />
                </label>
              </Space>
            </Space>

            {accountMissing.length > 0 ? (
              <Typography.Text data-testid="bank-account-missing" type="secondary">
                {t("bank.account_missing", { fields: joinFields(accountMissing) })}
              </Typography.Text>
            ) : null}
          </section>

          {mutation.isError ? <ConfirmError error={mutation.error} /> : null}

          <Button
            data-testid="bank-confirm-submit"
            type="primary"
            htmlType="submit"
            loading={mutation.isPending}
            disabled={submitDisabled}
          >
            {t("bank.confirm_submit")}
          </Button>
        </Space>
      </form>
    </Drawer>
  );
}

/** 422 INVALID_BANK_MAPPING renders each field error separately. */
function ConfirmError({ error }: { error: unknown }) {
  const { t } = useI18n();
  if (problemCode(error) !== "INVALID_BANK_MAPPING") return <ProblemAlert error={error} />;

  const problem = error as Partial<Schemas["Problem"]>;
  const errors = problem.errors ?? [];
  return (
    <Alert
      data-testid="bank-mapping-errors"
      type="error"
      showIcon
      message={t("bank.mapping_error_title")}
      description={
        <div>
          <div data-testid="bank-mapping-error-code">{problem.code}</div>
          {problem.detail ? <div data-testid="bank-mapping-error-detail">{problem.detail}</div> : null}
          {errors.length > 0 ? (
            <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
              {errors.map((item, index) => (
                <li key={`${item.loc.join(".")}-${index}`} data-testid="bank-mapping-error">
                  {item.loc.join(".")}: {item.msg}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      }
    />
  );
}
