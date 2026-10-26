import dayjs from "dayjs";
import type { Schemas } from "@/api/client";

type ExportStatus = Schemas["ExportStatus"];
type ExportItemStatus = Schemas["ExportItemStatus"];

export const EXPORT_STATUS_META: Record<ExportStatus, { label: string; color: string }> = {
  pending: { label: "待生成", color: "default" },
  building: { label: "生成中", color: "processing" },
  awaiting_approval: { label: "待批准", color: "gold" },
  approved: { label: "已批准", color: "green" },
  failed: { label: "生成失败", color: "red" },
};

export const EXPORT_ITEM_STATUS_META: Record<ExportItemStatus, { label: string; color: string }> = {
  generated: { label: "已生成", color: "green" },
  manual_required: { label: "需人工补充", color: "orange" },
  not_applicable: { label: "不适用", color: "default" },
  failed: { label: "生成失败", color: "red" },
};

export function exportStatusMeta(status: ExportStatus) {
  return EXPORT_STATUS_META[status] ?? { label: status, color: "default" };
}

export function exportItemStatusMeta(status: ExportItemStatus) {
  return EXPORT_ITEM_STATUS_META[status] ?? { label: status, color: "default" };
}

/** Never render an empty reason cell: every item must explain its outcome. */
export function itemReason(item: Schemas["ExportItem"]): string {
  if (typeof item.reason === "string" && item.reason.trim() !== "") return item.reason;
  if (item.status === "generated") return item.object_key ?? "已生成";
  if (item.status === "failed") return "生成失败（未提供原因）";
  return "未提供原因";
}

export function formatItemCounts(counts: Schemas["Export"]["item_counts"]): string {
  if (!counts) return "—";
  const parts = [
    `已生成 ${counts.generated ?? 0}`,
    `需人工 ${counts.manual_required ?? 0}`,
    `不适用 ${counts.not_applicable ?? 0}`,
  ];
  if (counts.failed) parts.push(`失败 ${counts.failed}`);
  return parts.join(" · ");
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  return dayjs(value).format("YYYY-MM-DD HH:mm");
}

export function formatRuleSetVersions(versions: Record<string, string>): string {
  const entries = Object.entries(versions);
  if (entries.length === 0) return "—";
  return entries.map(([code, version]) => `${code} v${version}`).join("、");
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}
