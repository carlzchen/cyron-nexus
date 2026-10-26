import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { Schemas } from "@/api/client";
import { server } from "@/test/msw/server";
import BankPage from "./index";
import { formatAmount, formatTxnAt } from "./format";
import {
  BANK_CONFIRM_PATH,
  BANK_PROJECT_ID,
  bankConfirmHandler,
  bankImportsHandler,
  bankTransactionsHandler,
  makeBankImport,
  makeBankTransaction,
  makeMapping,
  makeProblem,
} from "./bank.msw";

const FULL_ACCOUNT_NO = "6222021234567896789";

function renderBankPage(projectId: string = BANK_PROJECT_ID) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/projects/${projectId}/bank`]}>
        <Routes>
          <Route path="/projects/:id/bank" element={<BankPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function fillAccount(accountNo: string = FULL_ACCOUNT_NO) {
  fireEvent.change(screen.getByTestId("bank-account-holder"), { target: { value: "示例公司" } });
  fireEvent.change(screen.getByTestId("bank-account-bank"), { target: { value: "招商银行" } });
  fireEvent.change(screen.getByTestId("bank-account-no"), { target: { value: accountNo } });
}

async function openConfirmForm(importId: string) {
  const user = userEvent.setup();
  await user.click(await screen.findByTestId(`bank-confirm-open-${importId}`));
  await screen.findByTestId("bank-confirm-submit");
}

describe("BankPage", () => {
  test("AC1: every unified field is prefilled from proposed_mapping", async () => {
    const mapping = makeMapping();
    const proposed = makeBankImport({ proposed_mapping: mapping });
    server.use(bankImportsHandler([proposed]), bankTransactionsHandler([]));
    renderBankPage();

    await openConfirmForm(proposed.id);

    for (const [field, sourceColumn] of Object.entries(mapping.columns)) {
      expect(screen.getByTestId(`mapping-input-${field}`)).toHaveValue(sourceColumn);
    }
    expect(screen.queryByTestId("bank-mapping-missing")).toBeNull();
    expect(screen.getByTestId("mapping-input-txn_at")).toHaveValue("交易日期");
  });

  test("AC1: missing required fields disable submit and name each missing column", async () => {
    // direction_expr and counterparty_name are absent.
    const mapping = makeMapping({ columns: { txn_at: "交易日", amount: "发生额" } });
    const proposed = makeBankImport({ proposed_mapping: mapping });
    server.use(bankImportsHandler([proposed]), bankTransactionsHandler([]));
    renderBankPage();

    await openConfirmForm(proposed.id);
    fillAccount();

    const missing = await screen.findByTestId("bank-mapping-missing");
    expect(missing).toHaveTextContent("缺少必填列");
    expect(missing).toHaveTextContent("方向");
    expect(missing).toHaveTextContent("对手方名称");
    expect(screen.getByTestId("bank-confirm-submit")).toBeDisabled();
  });

  test("AC2: confirming a mapping refreshes the import to imported with row_count and balance_breaks", async () => {
    const proposed = makeBankImport();
    let current = [proposed];
    const posted: { body: Schemas["BankImportConfirm"] | null } = { body: null };

    server.use(
      http.get("/api/v1/projects/:project_id/bank/imports", () =>
        HttpResponse.json({ items: current, page: 1, size: 20, total: current.length }),
      ),
      bankTransactionsHandler([]),
      bankConfirmHandler((body, importId) => {
        posted.body = body;
        const updated: Schemas["BankImport"] = {
          ...proposed,
          id: importId,
          status: "imported",
          proposed_mapping: null,
          account_last4: "6789",
          row_count: 42,
          balance_breaks: 2,
          confirmed_at: "2026-10-25T09:00:00Z",
        };
        current = [updated];
        return updated;
      }),
    );
    renderBankPage();

    await openConfirmForm(proposed.id);
    fillAccount();
    // The suggested column can be changed per column via the dropdown/input.
    fireEvent.change(screen.getByTestId("mapping-input-counterparty_name"), {
      target: { value: "付款方名称" },
    });
    fireEvent.click(screen.getByTestId("bank-confirm-submit"));

    expect(await screen.findByTestId("bank-confirm-success")).toHaveTextContent("共 42 行");
    await waitFor(() =>
      expect(screen.getByTestId(`import-status-${proposed.id}`)).toHaveTextContent("已导入"),
    );
    expect(screen.getByTestId(`import-row-count-${proposed.id}`)).toHaveTextContent("42");
    expect(screen.getByTestId(`import-balance-breaks-${proposed.id}`)).toHaveTextContent("2");

    expect(posted.body).not.toBeNull();
    expect(posted.body?.account.account_no).toBe(FULL_ACCOUNT_NO);
    expect(posted.body?.proposed_mapping?.columns.counterparty_name).toBe("付款方名称");
    expect(posted.body?.proposed_mapping?.columns.txn_at).toBe("交易日期");
    expect(posted.body).not.toHaveProperty("mapping_id");
  });

  test("import list shows failed imports with their error and no confirm action", async () => {
    const failed = makeBankImport({
      id: "b3111111-1111-4111-8111-111111111111",
      status: "failed",
      error: "缺少必填列：金额",
      row_count: 0,
    });
    server.use(bankImportsHandler([failed]), bankTransactionsHandler([]));
    renderBankPage();

    expect(await screen.findByTestId(`import-status-${failed.id}`)).toHaveTextContent("导入失败");
    expect(screen.getByTestId(`import-error-${failed.id}`)).toHaveTextContent("缺少必填列：金额");
    expect(screen.queryByTestId(`bank-confirm-open-${failed.id}`)).toBeNull();
  });

  test("AC3: balance_ok=false rows stay visible, are highlighted and show an inline warning", async () => {
    const ok = makeBankTransaction({ id: "c2111111-1111-4111-8111-111111111111" });
    const broken = makeBankTransaction({
      id: "c3111111-1111-4111-8111-111111111111",
      balance_ok: false,
      balance: "900.00",
      amount: "50.00",
      direction: "out",
      summary: "往来款",
      source_row: 7,
    });
    const imported = makeBankImport({ status: "imported", row_count: 2, balance_breaks: 1 });

    server.use(bankImportsHandler([imported]), bankTransactionsHandler([ok, broken]));
    renderBankPage();

    await screen.findByTestId("bank-transactions");
    const brokenRow = await waitFor(() => {
      const element = document.querySelector(`tr[data-row-key="${broken.id}"]`);
      expect(element).not.toBeNull();
      return element as HTMLElement;
    });

    // The row is rendered, not silently dropped.
    expect(within(brokenRow).getByText("往来款")).toBeInTheDocument();
    expect(brokenRow).toHaveClass("bank-row-balance-break");
    expect(within(brokenRow).getByTestId(`balance-break-${broken.id}`)).toHaveTextContent("余额不连续");
    expect(screen.getByTestId("bank-balance-break-summary")).toHaveTextContent("1 行");

    const okRow = document.querySelector(`tr[data-row-key="${ok.id}"]`);
    expect(okRow).not.toBeNull();
    expect(okRow).not.toHaveClass("bank-row-balance-break");
  });

  test("AC4: accounts are masked to the last four everywhere, including the input echo", async () => {
    const proposed = makeBankImport();
    const imported = makeBankImport({
      id: "b2111111-1111-4111-8111-111111111111",
      status: "imported",
      account_last4: FULL_ACCOUNT_NO,
      row_count: 1,
      balance_breaks: 0,
    });
    // Even a full card number leaking into account_last4 is rendered as 6789.
    const txn = makeBankTransaction({ account_last4: FULL_ACCOUNT_NO });

    server.use(bankImportsHandler([proposed, imported]), bankTransactionsHandler([txn]));
    renderBankPage();

    const txnRow = await waitFor(() => {
      const element = document.querySelector(`tr[data-row-key="${txn.id}"]`);
      expect(element).not.toBeNull();
      return element as HTMLElement;
    });
    expect(within(txnRow).getByText("尾号 6789")).toBeInTheDocument();
    expect(
      within(screen.getByTestId(`bank-import-${imported.id}`)).getByText("尾号 6789"),
    ).toBeInTheDocument();

    await openConfirmForm(proposed.id);
    fireEvent.change(screen.getByTestId("bank-account-no"), { target: { value: FULL_ACCOUNT_NO } });
    expect(screen.getByTestId("bank-account-last4")).toHaveTextContent("尾号 6789");

    // The complete account number never appears in the rendered text.
    expect(document.body.textContent).not.toContain(FULL_ACCOUNT_NO);
    expect(screen.queryByText(new RegExp(FULL_ACCOUNT_NO))).toBeNull();
  });

  test("edge case: decimal strings get thousands separators and exactly two decimals without floats", async () => {
    expect(formatAmount("1234.5")).toBe("1,234.50");
    expect(formatAmount("1234567")).toBe("1,234,567.00");
    expect(formatAmount("-9876543.2")).toBe("-9,876,543.20");
    expect(formatAmount("0.1")).toBe("0.10");
    expect(formatAmount("0.005")).toBe("0.01");
    expect(formatAmount("0.004")).toBe("0.00");
    expect(formatAmount("999.999")).toBe("1,000.00");
    expect(formatAmount("garbage")).toBe("garbage");

    const txn = makeBankTransaction({
      id: "c4111111-1111-4111-8111-111111111111",
      amount: "1234.5",
      balance: "1234567.89",
    });
    server.use(bankImportsHandler([]), bankTransactionsHandler([txn]));
    renderBankPage();

    expect(await screen.findByTestId(`txn-amount-${txn.id}`)).toHaveTextContent("1,234.50 CNY");
    expect(screen.getByTestId(`txn-balance-${txn.id}`)).toHaveTextContent("1,234,567.89");
  });

  test("edge case: dates are displayed exactly as the RFC 3339 value returned by the backend", async () => {
    expect(formatTxnAt("2024-01-05T09:30:00Z")).toBe("2024-01-05T09:30:00Z");
    expect(formatTxnAt("2024-01-05T17:30:00+08:00")).toBe("2024-01-05T17:30:00+08:00");

    const utc = makeBankTransaction({
      id: "c5111111-1111-4111-8111-111111111111",
      txn_at: "2024-01-05T09:30:00Z",
    });
    const offset = makeBankTransaction({
      id: "c6111111-1111-4111-8111-111111111111",
      txn_at: "2024-01-05T17:30:00+08:00",
    });
    server.use(bankImportsHandler([]), bankTransactionsHandler([utc, offset]));
    renderBankPage();

    expect(await screen.findByTestId(`txn-date-${utc.id}`)).toHaveTextContent("2024-01-05T09:30:00Z");
    expect(screen.getByTestId(`txn-date-${offset.id}`)).toHaveTextContent("2024-01-05T17:30:00+08:00");
  });

  test("edge case: an empty final page only says 无数据 without a misleading empty message", async () => {
    const txn = makeBankTransaction({ id: "c7111111-1111-4111-8111-111111111111" });
    server.use(
      bankImportsHandler([]),
      bankTransactionsHandler((page) => (page === 1 ? [txn] : []), 21),
    );
    renderBankPage();

    expect(await screen.findByTestId(`txn-amount-${txn.id}`)).toBeInTheDocument();
    fireEvent.click(screen.getByTitle("2"));

    expect(await screen.findByTestId("bank-tx-empty")).toHaveTextContent("无数据");
    expect(screen.getByTestId("bank-tx-total")).toHaveTextContent("共 21 条");
    expect(screen.queryByText("暂无交易明细")).toBeNull();
    expect(screen.queryByText("还没有任何交易")).toBeNull();
  });

  test("edge case: 422 INVALID_BANK_MAPPING errors are shown item by item", async () => {
    const proposed = makeBankImport();
    server.use(
      bankImportsHandler([proposed]),
      bankTransactionsHandler([]),
      http.post(BANK_CONFIRM_PATH, () =>
        HttpResponse.json(
          makeProblem("INVALID_BANK_MAPPING", 422, "列映射无效", [
            { loc: ["body", "proposed_mapping", "columns", "amount"], msg: "源列名不存在：发生额" },
            { loc: ["body", "proposed_mapping", "columns", "counterparty_name"], msg: "必填列未映射" },
          ]),
          { status: 422 },
        ),
      ),
    );
    renderBankPage();

    await openConfirmForm(proposed.id);
    fillAccount();
    fireEvent.click(screen.getByTestId("bank-confirm-submit"));

    const items = await screen.findAllByTestId("bank-mapping-error");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("proposed_mapping.columns.amount: 源列名不存在：发生额");
    expect(items[1]).toHaveTextContent("proposed_mapping.columns.counterparty_name: 必填列未映射");
    expect(screen.getByTestId("bank-mapping-errors")).toHaveTextContent("INVALID_BANK_MAPPING");
  });
});
