import { describe, expect, it } from "vitest";
import { buildBrief, cleanName, shortDoc } from "./model";
import { briefToWordHtml } from "./word";

const quote = (page: number) => ({ document_id: "d1", document_title: "X公司首次公开发行股票并在科创板上市招股说明书", page_start: page, page_end: page, printed_page: null, text: `原文${page}`, bboxes: null });
const trade = (kind: string, name: string, year: number, amount: string, page: number) =>
  ({ id: `${kind}${name}${year}`, kind, subject: null, object: null, payload: { counterparty_name: name, year, rank: 1, amount: { raw_text: amount, unit_text: "万元" }, share: { raw_text: "5%" } }, quote: quote(page) }) as never;
const flag = (rule_id: string, outcome: string, subject: string | null, object: string | null = subject, missing: string[] = []) =>
  ({ id: rule_id + subject, rule_id, title: rule_id, severity: "high", outcome, subject: subject && { name: subject }, object: object && { name: object }, missing_requirements: missing }) as never;

describe("buildBrief", () => {
  const b = buildBrief({
    project: { title: "X公司首次公开发行股票并在科创板上市" } as never,
    documents: [{ title: "招股书", page_count: 300, parse_status: "parsed" }] as never,
    flags: [
      flag("CN-04", "hit", "甲公司"), flag("CN-04", "hit", "甲公司"), flag("CN-04", "hit", "供应商A"),
      flag("CN-11", "hit", "X公司首次公开发行股票并在科创板上市", "乙合伙企业（有限合伙），系发行人股东"),
      flag("CN-05", "data_insufficient", null, null, ["registry:basic"]),
    ],
    facts: [trade("top_customer", "甲公司", 2024, "10.00", 5), trade("top_supplier", "甲•公司", 2024, "10.00", 9)],
  });

  it("dedupes hits, ignores anonymised parties and keeps evidence pages", () => {
    expect(b.company).toBe("X公司");
    expect(b.findings).toHaveLength(1);
    expect(b.ignored).toEqual(["供应商A"]);
    expect(b.findings[0].evidence.map((e) => e.page)).toEqual([5, 9]);
    expect(b.findings[0].why).toContain("可能为抽取误差");
  });

  it("groups platforms, cleans names and explains gaps", () => {
    expect(b.notices[0].rows).toEqual([{ name: "乙合伙企业（有限合伙）" }]);
    expect(b.gaps[0].need).toContain("工商登记");
  });

  it("renders a Word document with the verdict first", () => {
    const html = briefToWordHtml(b, "结论文字", "2026/11/6");
    expect(html.indexOf("结论文字")).toBeLessThan(html.indexOf("重点关注事项"));
    expect(html).toContain("招股说明书，第 5 页");
  });

  it("helpers", () => {
    expect(cleanName("约翰内斯•海德汉，系发行人股东")).toBe("约翰内斯·海德汉");
    expect(shortDoc("关于A公司首次公开发行股票的法律意见书")).toBe("法律意见书");
  });
});
