import dayjs from "dayjs";
import type { Schemas } from "@/api/client";
import type { MessageKey } from "@/i18n/messages";

/** Callers pass their `t()` so every label follows the selected display language. */
type Translator = (key: MessageKey | string, vars?: Record<string, string | number>) => string;

type ExportStatus = Schemas["ExportStatus"];
type ExportItemStatus = Schemas["ExportItemStatus"];

const EXPORT_STATUS_META: Record<ExportStatus, { label: MessageKey; color: string }> = {
  pending: { label: "exports.status.pending", color: "default" },
  building: { label: "exports.status.building", color: "processing" },
  awaiting_approval: { label: "exports.status.awaiting_approval", color: "gold" },
  approved: { label: "exports.status.approved", color: "green" },
  failed: { label: "exports.status.failed", color: "red" },
};

const EXPORT_ITEM_STATUS_META: Record<ExportItemStatus, { label: MessageKey; color: string }> = {
  generated: { label: "exports.item_status.generated", color: "green" },
  manual_required: { label: "exports.item_status.manual_required", color: "orange" },
  not_applicable: { label: "exports.item_status.not_applicable", color: "default" },
  failed: { label: "exports.item_status.failed", color: "red" },
};

export function exportStatusMeta(status: ExportStatus, t: Translator) {
  const meta = EXPORT_STATUS_META[status];
  return meta === undefined ? { label: status, color: "default" } : { label: t(meta.label), color: meta.color };
}

export function exportItemStatusMeta(status: ExportItemStatus, t: Translator) {
  const meta = EXPORT_ITEM_STATUS_META[status];
  return meta === undefined ? { label: status, color: "default" } : { label: t(meta.label), color: meta.color };
}

/** Never render an empty reason cell: every item must explain its outcome. */
export function itemReason(item: Schemas["ExportItem"], t: Translator): string {
  if (typeof item.reason === "string" && item.reason.trim() !== "") return item.reason;
  if (item.status === "generated") return item.object_key ?? t("exports.item_reason.generated");
  if (item.status === "failed") return t("exports.item_reason.failed");
  return t("exports.item_reason.missing");
}

export function formatItemCounts(counts: Schemas["Export"]["item_counts"], t: Translator): string {
  if (!counts) return "—";
  const parts = [
    t("exports.counts.generated", { count: counts.generated ?? 0 }),
    t("exports.counts.manual", { count: counts.manual_required ?? 0 }),
    t("exports.counts.not_applicable", { count: counts.not_applicable ?? 0 }),
  ];
  if (counts.failed) parts.push(t("exports.counts.failed", { count: counts.failed }));
  return parts.join(t("exports.counts.separator"));
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  return dayjs(value).format("YYYY-MM-DD HH:mm");
}

export function formatRuleSetVersions(versions: Record<string, string>, t: Translator): string {
  const entries = Object.entries(versions);
  if (entries.length === 0) return "—";
  return entries.map(([code, version]) => `${code} v${version}`).join(t("exports.list_separator"));
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}
