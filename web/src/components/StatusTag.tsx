import { Tag } from "antd";

type StatusMeta = { label: string; color: string };

const STATUS_META: Record<string, StatusMeta> = {
  // Project status (contracts/ts/api.d.ts#ProjectStatus)
  created: { label: "已创建", color: "default" },
  ingesting: { label: "采集中", color: "processing" },
  parsing: { label: "解析中", color: "processing" },
  extracting: { label: "抽取中", color: "processing" },
  enriching: { label: "工商查询中", color: "processing" },
  graphing: { label: "建图中", color: "processing" },
  ruling: { label: "规则计算中", color: "processing" },
  reviewing: { label: "待复核", color: "gold" },
  drafting: { label: "起草中", color: "processing" },
  done: { label: "已完成", color: "success" },
  partial: { label: "部分完成", color: "warning" },
  failed: { label: "失败", color: "error" },
  // Pipeline task status
  queued: { label: "排队中", color: "default" },
  running: { label: "运行中", color: "processing" },
  succeeded: { label: "成功", color: "success" },
  dead: { label: "死信", color: "error" },
  skipped: { label: "已跳过", color: "default" },
  cancelled: { label: "已取消", color: "default" },
  // Parse / review / candidate status
  pending: { label: "待处理", color: "default" },
  parsed: { label: "已解析", color: "success" },
  open: { label: "待复核", color: "gold" },
  confirmed: { label: "已确认", color: "success" },
  dismissed: { label: "已驳回", color: "default" },
};

export function statusLabel(status: string): string {
  return STATUS_META[status]?.label ?? status;
}

/** Human-readable Chinese tag for project, task and review statuses. */
export function StatusTag({ status }: { status: string }) {
  const meta = STATUS_META[status] ?? { label: status, color: "default" };
  return (
    <Tag data-testid="status-tag" color={meta.color}>
      {meta.label}
    </Tag>
  );
}

export default StatusTag;
