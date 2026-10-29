import { useMemo, useState } from "react";
import type { CSSProperties, FormEvent } from "react";
import { Alert, Button, Card, Drawer, Empty, Input, List, Space, Spin, Table, Tag, Typography, theme } from "antd";
import type { TableProps } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { ProblemAlert } from "@/components";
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
} from "./format";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const PAGE_SIZE = 20;

const FIELD_INPUT_STYLE: CSSProperties = {
  display: "block",
  width: "100%",
  marginTop: 4,
  padding: "4px 8px",
};

const TRANSACTION_COLUMNS: TableProps<Schemas["BankTransaction"]>["columns"] = [
  {
    title: "账号",
    dataIndex: "account_last4",
    render: (value: string, record) => (
      <span data-testid={`txn-account-${record.id}`}>{formatAccount(value)}</span>
    ),
  },
  {
    title: "日期",
    dataIndex: "txn_at",
    render: (value: string, record) => <span data-testid={`txn-date-${record.id}`}>{formatTxnAt(value)}</span>,
  },
  {
    title: "方向",
    dataIndex: "direction",
    render: (value: Schemas["BankTransaction"]["direction"]) => (
      <Tag color={value === "in" ? "green" : "red"}>{DIRECTION_LABELS[value]}</Tag>
    ),
  },
  {
    title: "金额",
    dataIndex: "amount",
    align: "right",
    render: (value: string, record) => (
      <span data-testid={`txn-amount-${record.id}`}>
        {formatAmount(value)} {record.currency}
      </span>
    ),
  },
  {
    title: "余额",
    dataIndex: "balance",
    align: "right",
    render: (value: string | null | undefined, record) => (
      <Space size={4} wrap>
        <span data-testid={`txn-balance-${record.id}`}>{value === null || value === undefined ? "—" : formatAmount(value)}</span>
        {!record.balance_ok ? (
          <Tag data-testid={`balance-break-${record.id}`} color="error">
            余额不连续
          </Tag>
        ) : null}
      </Space>
    ),
  },
  {
    title: "对手方",
    key: "counterparty",
    render: (_value, record) => <span data-testid={`txn-counterparty-${record.id}`}>{counterpartyLabel(record)}</span>,
  },
  {
    title: "摘要",
    dataIndex: "summary",
    render: (value: string | null | undefined) => value ?? "—",
  },
  {
    title: "来源行号",
    dataIndex: "source_row",
    render: (value: number, record) => <span data-testid={`txn-source-row-${record.id}`}>第 {value} 行</span>,
  },
];

/** Bank statement imports, column-mapping confirmation and unified transactions. */
export default function BankPage() {
  const { token } = theme.useToken();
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
            银行流水
          </Typography.Title>
          <Typography.Text type="secondary">
            未知银行格式需确认列映射后才会导入；账号只显示后四位，余额不连续的行会高亮并保留。
          </Typography.Text>
        </div>

        {!validProject ? (
          <Alert data-testid="bank-invalid-project" type="warning" showIcon message="无效的项目 ID" />
        ) : null}

        {successMessage !== null ? (
          <Alert data-testid="bank-confirm-success" type="success" showIcon message={successMessage} />
        ) : null}

        {validProject && importsQuery.isPending ? (
          <div data-testid="bank-imports-loading">
            <Spin /> <Typography.Text type="secondary">加载流水导入…</Typography.Text>
          </div>
        ) : null}

        {validProject && importsQuery.isError ? <ProblemAlert error={importsQuery.error} /> : null}

        {validProject && importsQuery.isSuccess ? (
          <Card data-testid="bank-imports" size="small" title={`流水导入（${imports.length}）`}>
            {imports.length === 0 ? (
              <Empty data-testid="bank-imports-empty" description="暂无流水导入" />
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
            title="交易明细"
            extra={
              transactionsQuery.data ? (
                <Typography.Text data-testid="bank-tx-total" type="secondary">
                  共 {transactionsQuery.data.total} 条
                </Typography.Text>
              ) : null
            }
          >
            {transactionsQuery.isPending ? (
              <div data-testid="bank-transactions-loading">
                <Spin /> <Typography.Text type="secondary">加载交易明细…</Typography.Text>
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
                    message={`本页 ${balanceBreaks} 行余额不连续，已高亮并保留，未丢弃任何行`}
                  />
                ) : null}

                <Table<Schemas["BankTransaction"]>
                  rowKey="id"
                  size="small"
                  dataSource={transactions}
                  columns={TRANSACTION_COLUMNS}
                  rowClassName={(record) => (record.balance_ok ? "bank-row" : "bank-row bank-row-balance-break")}
                  onRow={(record) => ({
                    style: record.balance_ok ? undefined : { background: token.colorErrorBg },
                  })}
                  locale={{ emptyText: <span data-testid="bank-tx-empty">无数据</span> }}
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
              `列映射已确认：共 ${updated.row_count} 行，余额不连续 ${updated.balance_breaks} 行`,
            );
          }}
        />
      ) : null}
    </div>
  );
}

function ImportRow({ item, onConfirm }: { item: Schemas["BankImport"]; onConfirm: () => void }) {
  const meta = IMPORT_STATUS_META[item.status];
  const canConfirm = item.status === "proposed" || item.status === "confirmed";

  return (
    <div data-testid={`bank-import-${item.id}`} style={{ width: "100%" }}>
      <Space direction="vertical" size={4} style={{ width: "100%" }}>
        <Space wrap size={8}>
          <Tag data-testid={`import-status-${item.id}`} color={meta.color}>
            {meta.label}
          </Tag>
          <Typography.Text strong>{item.document_title ?? "未命名流水"}</Typography.Text>
          {item.account_last4 ? (
            <Typography.Text type="secondary">{formatAccount(item.account_last4)}</Typography.Text>
          ) : null}
          {item.mapping_bank_code ? <Tag>{item.mapping_bank_code}</Tag> : null}
          {item.status === "proposed" ? <Tag>未知银行格式</Tag> : null}
        </Space>

        {item.status === "imported" ? (
          <Space wrap size="large">
            <Typography.Text data-testid={`import-row-count-${item.id}`}>共 {item.row_count} 行</Typography.Text>
            <Typography.Text data-testid={`import-balance-breaks-${item.id}`}>
              余额不连续 {item.balance_breaks} 行
            </Typography.Text>
          </Space>
        ) : null}

        {item.status === "failed" ? (
          <Alert
            data-testid={`import-error-${item.id}`}
            type="error"
            showIcon
            message={`导入失败：${item.error ?? "未知错误"}`}
          />
        ) : null}

        {item.status === "confirmed" ? (
          <Typography.Text type="secondary">列映射已确认，等待导入</Typography.Text>
        ) : null}

        {canConfirm ? (
          <Button data-testid={`bank-confirm-open-${item.id}`} type="primary" onClick={onConfirm}>
            {item.status === "proposed" ? "确认列映射" : "继续导入"}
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
    const missing: string[] = [];
    if (holderName.trim() === "") missing.push("开户人名称");
    if (bankName.trim() === "") missing.push("开户银行");
    if (accountNo.trim() === "") missing.push("账号");
    else if (accountNo.trim().length < 4) missing.push("账号（至少 4 位）");
    if (!/^[A-Z]{3}$/.test(currency.trim())) missing.push("币种（3 位大写字母）");
    return missing;
  }, [holderName, bankName, accountNo, currency]);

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
      title={`确认列映射 · ${bankImport.document_title ?? bankImport.id.slice(0, 8)}`}
      data-testid="bank-confirm-drawer"
    >
      <form onSubmit={submit}>
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          {knownMapping ? (
            <Alert
              data-testid="bank-known-mapping"
              type="info"
              showIcon
              message={`使用已知银行映射模板${bankImport.mapping_bank_code ? `（${bankImport.mapping_bank_code}）` : ""}`}
            />
          ) : (
            <section>
              <Typography.Title level={5} style={{ marginTop: 0 }}>
                列映射
              </Typography.Title>
              <Typography.Paragraph type="secondary" style={{ marginBottom: 8 }}>
                统一字段 ↔ 源列名（已预填 LLM 建议，可逐列下拉或输入修改）。
                表头行：第 {proposed?.header_row ?? 1} 行。
              </Typography.Paragraph>

              <Space direction="vertical" size="small" style={{ width: "100%" }}>
                {MAPPING_FIELDS.map((field) => (
                  <label key={field.key} data-testid={`mapping-field-${field.key}`} style={{ display: "block" }}>
                    <span>
                      {field.label}
                      {field.required ? <span style={{ color: "#cf1322" }}> *</span> : null}
                    </span>
                    <input
                      data-testid={`mapping-input-${field.key}`}
                      list={datalistId}
                      value={columns[field.key] ?? ""}
                      placeholder="选择或输入源列名"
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
                    <span>借方列（debit）</span>
                    <input
                      data-testid="mapping-input-debit"
                      list={datalistId}
                      value={debit}
                      placeholder="借贷分列时填写"
                      onChange={(event) => setDebit(event.target.value)}
                      style={FIELD_INPUT_STYLE}
                    />
                  </label>
                  <label style={{ display: "block", flex: 1 }}>
                    <span>贷方列（credit）</span>
                    <input
                      data-testid="mapping-input-credit"
                      list={datalistId}
                      value={credit}
                      placeholder="借贷分列时填写"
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
                  message={`缺少必填列：${missingFields.join("、")}`}
                />
              ) : null}
            </section>
          )}

          <section>
            <Typography.Title level={5} style={{ marginTop: 0 }}>
              账号信息
            </Typography.Title>
            <Typography.Paragraph type="secondary" style={{ marginBottom: 8 }}>
              完整账号仅用于服务端加密存储，页面只回显后四位。
            </Typography.Paragraph>

            <Space direction="vertical" size="small" style={{ width: "100%" }}>
              <label style={{ display: "block" }}>
                <span>开户人名称 *</span>
                <Input
                  data-testid="bank-account-holder"
                  value={holderName}
                  onChange={(event) => setHolderName(event.target.value)}
                />
              </label>
              <label style={{ display: "block" }}>
                <span>开户银行 *</span>
                <Input
                  data-testid="bank-account-bank"
                  value={bankName}
                  onChange={(event) => setBankName(event.target.value)}
                />
              </label>
              <label style={{ display: "block" }}>
                <span>账号 *</span>
                <Input
                  data-testid="bank-account-no"
                  value={accountNo}
                  inputMode="numeric"
                  onChange={(event) => setAccountNo(event.target.value)}
                />
              </label>
              <Typography.Text data-testid="bank-account-last4" type="secondary">
                {last4 === "" ? "输入账号后显示尾号" : `回显：尾号 ${last4}`}
              </Typography.Text>

              <Space size="middle" style={{ width: "100%" }}>
                <label style={{ display: "block" }}>
                  <span>账户类型</span>
                  <select
                    data-testid="bank-account-type"
                    value={accountType}
                    onChange={(event) => setAccountType(event.target.value as "corporate" | "personal")}
                    style={FIELD_INPUT_STYLE}
                  >
                    <option value="corporate">对公</option>
                    <option value="personal">对私</option>
                  </select>
                </label>
                <label style={{ display: "block" }}>
                  <span>币种</span>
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
                请填写：{accountMissing.join("、")}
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
            确认并导入
          </Button>
        </Space>
      </form>
    </Drawer>
  );
}

/** 422 INVALID_BANK_MAPPING renders each field error separately. */
function ConfirmError({ error }: { error: unknown }) {
  if (problemCode(error) !== "INVALID_BANK_MAPPING") return <ProblemAlert error={error} />;

  const problem = error as Partial<Schemas["Problem"]>;
  const errors = problem.errors ?? [];
  return (
    <Alert
      data-testid="bank-mapping-errors"
      type="error"
      showIcon
      message="列映射不完整，请逐项修正"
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
