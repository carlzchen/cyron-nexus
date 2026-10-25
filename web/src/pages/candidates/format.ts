import type { Schemas } from "@/api/client";

/** Contract confidence is a 0–1 decimal string; render it as a percentage. */
export function formatConfidence(value: string): string {
  const raw = value.trim();
  const match = /^([+-]?)(\d+)(?:\.(\d+))?$/.exec(raw);
  if (match === null) return value;

  const sign = match[1] === "-" ? "-" : "";
  const fraction = (match[3] ?? "").padEnd(2, "0");
  const integer = `${match[2]}${fraction.slice(0, 2)}`.replace(/^0+(?=\d)/, "");
  const decimals = fraction.slice(2).replace(/0+$/, "");
  return `${sign}${integer || "0"}${decimals ? `.${decimals}` : ""}%`;
}

export const CANDIDATE_KIND_LABELS: Record<Schemas["Candidate"]["kind"], string> = {
  possibly_same_person: "疑似同一人",
  possibly_same_company: "疑似同一公司",
};

export const EVIDENCE_REASON_LABELS: Record<Schemas["CandidateEvidence"]["reason"], string> = {
  same_employer: "同任职单位",
  same_birth_year: "同出生年份",
  same_resume_snippet: "简历片段相同",
  same_address: "同地址",
  same_name: "同名",
};

export const CANDIDATE_DECISIONS: { value: Schemas["CandidateReviewCreate"]["decision"]; label: string }[] = [
  { value: "confirm", label: "确认同一" },
  { value: "dismiss", label: "驳回" },
  { value: "comment", label: "备注" },
];

export const CANDIDATE_STATUS_OPTIONS: { value: "all" | Schemas["CandidateStatus"]; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "pending", label: "待处理" },
  { value: "confirmed", label: "已确认" },
  { value: "dismissed", label: "已驳回" },
];

export function problemCode(error: unknown): string | null {
  if (typeof error !== "object" || error === null) return null;
  const code = (error as { code?: unknown }).code;
  return typeof code === "string" ? code : null;
}
