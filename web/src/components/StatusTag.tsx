import { Tag } from "antd";
import { hasMessage, translate, useI18n } from "@/i18n";

const STATUS_COLOR: Record<string, string> = {
  // Project status (contracts/ts/api.d.ts#ProjectStatus)
  created: "default",
  ingesting: "processing",
  parsing: "processing",
  extracting: "processing",
  enriching: "processing",
  graphing: "processing",
  ruling: "processing",
  reviewing: "gold",
  drafting: "processing",
  done: "success",
  partial: "warning",
  failed: "error",
  // Pipeline task status
  queued: "default",
  running: "processing",
  succeeded: "success",
  dead: "error",
  skipped: "default",
  cancelled: "default",
  // Parse / review / candidate status
  pending: "default",
  parsed: "success",
  open: "gold",
  confirmed: "success",
  dismissed: "default",
};

/** zh-CN label for callers that are not React components (plain helpers). */
export function statusLabel(status: string): string {
  const key = `status.${status}`;
  return hasMessage(key) ? translate("zh-CN", key) : status;
}

/** Human-readable tag for project, task and review statuses, in the selected language. */
export function StatusTag({ status }: { status: string }) {
  const { t } = useI18n();
  const key = `status.${status}`;
  return (
    <Tag data-testid="status-tag" color={STATUS_COLOR[status] ?? "default"}>
      {hasMessage(key) ? t(key) : status}
    </Tag>
  );
}

export default StatusTag;
