import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const BANK_PROJECT_ID = "a1111111-1111-4111-8111-111111111111";

export function makeMapping(
  overrides: Partial<Schemas["BankColumnMapping"]> = {},
): Schemas["BankColumnMapping"] {
  return {
    header_row: 1,
    columns: {
      txn_at: "交易日期",
      amount: "发生额",
      direction_expr: "借贷标志",
      counterparty_name: "对方户名",
      balance: "余额",
      summary: "摘要",
      counterparty_account: "对方账号",
      currency: "币种",
    },
    amount_sign: "as_is",
    ...overrides,
  };
}

export function makeBankImport(overrides: Partial<Schemas["BankImport"]> = {}): Schemas["BankImport"] {
  return {
    id: "b1111111-1111-4111-8111-111111111111",
    project_id: BANK_PROJECT_ID,
    document_id: "d1111111-1111-4111-8111-111111111111",
    document_title: "招商银行流水.xlsx",
    status: "proposed",
    mapping_id: null,
    mapping_bank_code: null,
    proposed_mapping: makeMapping(),
    account_id: null,
    account_last4: null,
    row_count: 0,
    balance_breaks: 0,
    error: null,
    confirmed_at: null,
    created_at: "2026-10-25T08:00:00Z",
    ...overrides,
  };
}

export function makeBankTransaction(
  overrides: Partial<Schemas["BankTransaction"]> = {},
): Schemas["BankTransaction"] {
  return {
    id: "c1111111-1111-4111-8111-111111111111",
    import_id: "b1111111-1111-4111-8111-111111111111",
    account_id: "e1111111-1111-4111-8111-111111111111",
    account_last4: "6789",
    txn_at: "2024-01-05T09:30:00Z",
    amount: "1234.50",
    direction: "in",
    balance: "2234.50",
    currency: "CNY",
    counterparty_name: "甲公司",
    counterparty_last4: "4321",
    counterparty_entity: null,
    summary: "货款",
    source_row: 2,
    balance_ok: true,
    paired_txn_id: null,
    ...overrides,
  };
}

export function makeProblem(
  code: Schemas["ErrorCode"],
  status: number,
  detail: string,
  errors?: Schemas["FieldError"][],
): Schemas["Problem"] {
  return {
    type: `https://nexus.local/errors/${code.toLowerCase()}`,
    title: code,
    status,
    code,
    detail,
    trace_id: "0123456789abcdef0123456789abcdef",
    ...(errors !== undefined ? { errors } : {}),
  };
}

export function bankImportsHandler(imports: Schemas["BankImport"][]) {
  return http.get("/api/v1/projects/:project_id/bank/imports", () =>
    HttpResponse.json({
      items: imports,
      page: 1,
      size: 20,
      total: imports.length,
    }),
  );
}

export type TransactionsResponder = (page: number, size: number) => Schemas["BankTransaction"][];

export function bankTransactionsHandler(
  items: Schemas["BankTransaction"][] | TransactionsResponder,
  total?: number,
) {
  return http.get("/api/v1/projects/:project_id/bank/transactions", ({ request }) => {
    const url = new URL(request.url);
    const page = Number(url.searchParams.get("page") ?? "1");
    const size = Number(url.searchParams.get("size") ?? "20");
    const pageItems =
      typeof items === "function" ? items(page, size) : items.slice((page - 1) * size, page * size);
    return HttpResponse.json({
      items: pageItems,
      page,
      size,
      total: total ?? (typeof items === "function" ? pageItems.length : items.length),
    });
  });
}

/** Literal `:confirm` suffix needs a RegExp in MSW (otherwise treated as a param). */
export const BANK_CONFIRM_PATH = /\/api\/v1\/projects\/[^/]+\/bank\/imports\/[^/]+(?::|%3A)confirm$/i;

export function bankConfirmHandler(
  onConfirm: (body: Schemas["BankImportConfirm"], importId: string) => Schemas["BankImport"],
) {
  return http.post(BANK_CONFIRM_PATH, async ({ request }) => {
    const url = new URL(request.url);
    const rawImportId = url.pathname.split("/").pop() ?? "";
    const importId = decodeURIComponent(rawImportId.replace(/(?::|%3A)confirm$/i, ""));
    const body = (await request.json()) as Schemas["BankImportConfirm"];
    return HttpResponse.json(onConfirm(body, importId));
  });
}
