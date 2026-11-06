/** Word export: an HTML document Word and WPS open natively (.doc), styled like a printed working paper. */
import { shortDoc, type Brief, type Finding, type Row } from "./model";

export const esc = (s: string) => s.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c] ?? c);

export function table(rows: Row[], cols: [string, string][]): string {
  if (!rows.length) return "<p class=muted>无</p>";
  const head = cols.map(([, label]) => `<th>${esc(label)}</th>`).join("");
  const body = rows.map((r) => `<tr>${cols.map(([k]) => `<td>${esc(r[k] ?? "")}</td>`).join("")}</tr>`).join("");
  return `<table><tr>${head}</tr>${body}</table>`;
}

function finding(f: Finding, n: number): string {
  const ev = f.evidence.map((e) => `<li>${esc(shortDoc(e.document))}，第 ${e.page} 页：“${esc(e.text.slice(0, 160))}”</li>`).join("");
  const rows = f.rows.length && f.rows[0].side
    ? table(f.rows, [["side", "身份"], ["year", "年度"], ["rank", "排名"], ["amount", "金额"], ["share", "占比"]])
    : table(f.rows, [["name", "名称"]]);
  return `<h3>${n}. ${esc(f.title)}：${esc(f.subject)}</h3>
<p><b>为什么关注：</b>${esc(f.why)}</p>${rows}
<p><b>建议动作：</b>${esc(f.action)}</p>${ev ? `<p><b>证据：</b></p><ul>${ev}</ul>` : ""}`;
}

export const DOC_CSS = `body{font-family:"Songti SC","SimSun",serif;font-size:11pt;color:#1b2430;line-height:1.6}
h1{font-size:20pt;color:#0B2545;margin:0}h2{font-size:14pt;color:#0B2545;border-bottom:1.5pt solid #B08D57;padding-bottom:3pt;margin-top:20pt}
h3{font-size:12pt;color:#7a1f1f}table{border-collapse:collapse;width:100%;margin:6pt 0}th{background:#0B2545;color:#fff;font-weight:normal}
th,td{border:.5pt solid #c9c2b3;padding:3pt 6pt;font-size:9.5pt;text-align:left}.muted{color:#888}.verdict{background:#f6f1e6;border-left:4pt solid #B08D57;padding:8pt 12pt}`;

export function briefToWordHtml(b: Brief, verdict: string, generatedAt: string): string {

  const n = b.findings.length;
  return `<html><head><meta charset="utf-8"><title>${esc(b.company)} 关联关系核查报告</title><style>${DOC_CSS}</style></head><body>
<p class=muted>CYRON NEXUS · 关联关系核查报告</p><h1>${esc(b.company)}</h1>
<p class=muted>生成时间 ${esc(generatedAt)} · 依据 ${b.stats.documents} 份公开文件、${b.stats.pages} 页、${b.stats.facts} 条抽取事实。本报告为自动生成的核查线索，需经人工复核后方可作为结论使用。</p>
<h2>一、核查结论</h2><div class=verdict>${esc(verdict)}</div>
<h2>二、重点关注事项（${n}）</h2>${b.findings.map((f, i) => finding(f, i + 1)).join("") || "<p>未发现高风险事项。</p>"}
${b.notices.length ? `<h2>三、一般提示</h2>${b.notices.map((f, i) => finding(f, i + 1)).join("")}` : ""}
<h2>四、资料缺口</h2>${table(b.gaps.map((g) => ({ ...g })), [["ruleId", "规则"], ["title", "无法判断的事项"], ["need", "需补充的资料"]])}
<h2>五、股权结构</h2>${table(b.shareholders, [["name", "股东"], ["type", "类型"], ["ratio", "持股比例"]])}
<h2>六、前五大客户</h2>${table(b.customers, [["year", "年度"], ["rank", "排名"], ["name", "客户"], ["amount", "金额"], ["share", "占比"]])}
<h2>七、前五大供应商</h2>${table(b.suppliers, [["year", "年度"], ["rank", "排名"], ["name", "供应商"], ["amount", "金额"], ["share", "占比"]])}
<h2>八、已披露关联方（${b.related.length}）</h2>${table(b.related, [["name", "关联方"], ["relation", "关联关系"]])}
<h2>九、董监高</h2>${table(b.officers, [["name", "姓名"], ["position", "职务"]])}
<h2>十、子公司及参股公司</h2>${table(b.subsidiaries, [["name", "公司"], ["ratio", "持股"]])}
<h2>附录：核查依据文件</h2>${table(b.documents.map((d) => ({ title: d.title, pages: String(d.pages) })), [["title", "文件"], ["pages", "页数"]])}
</body></html>`;
}

export function saveDoc(html: string, filename: string) {
  const blob = new Blob(["\uFEFF", html], { type: "application/msword" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function downloadWord(b: Brief, verdict: string, generatedAt: string) {
  const blob = new Blob(["﻿", briefToWordHtml(b, verdict, generatedAt)], { type: "application/msword" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${b.company}-关联关系核查报告.doc`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
