import type { Schemas } from "@/api/client";
import type { MessageKey } from "@/i18n/messages";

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

/** Labels are message keys; callers translate them at render time. */
export const CANDIDATE_KIND_LABELS: Record<Schemas["Candidate"]["kind"], MessageKey> = {
  possibly_same_person: "candidates.kind_possibly_same_person",
  possibly_same_company: "candidates.kind_possibly_same_company",
};

export const EVIDENCE_REASON_LABELS: Record<Schemas["CandidateEvidence"]["reason"], MessageKey> = {
  same_employer: "candidates.evidence_same_employer",
  same_birth_year: "candidates.evidence_same_birth_year",
  same_resume_snippet: "candidates.evidence_same_resume_snippet",
  same_address: "candidates.evidence_same_address",
  same_name: "candidates.evidence_same_name",
};

export const CANDIDATE_DECISIONS: { value: Schemas["CandidateReviewCreate"]["decision"]; labelKey: MessageKey }[] = [
  { value: "confirm", labelKey: "candidates.decision_confirm" },
  { value: "dismiss", labelKey: "candidates.decision_dismiss" },
  { value: "comment", labelKey: "candidates.decision_comment" },
];

export const CANDIDATE_STATUS_OPTIONS: { value: "all" | Schemas["CandidateStatus"]; labelKey: MessageKey }[] = [
  { value: "all", labelKey: "candidates.filter_all" },
  { value: "pending", labelKey: "candidates.filter_pending" },
  { value: "confirmed", labelKey: "candidates.filter_confirmed" },
  { value: "dismissed", labelKey: "candidates.filter_dismissed" },
];

export function problemCode(error: unknown): string | null {
  if (typeof error !== "object" || error === null) return null;
  const code = (error as { code?: unknown }).code;
  return typeof code === "string" ? code : null;
}
