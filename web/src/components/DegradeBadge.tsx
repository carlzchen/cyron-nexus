import { Tag, Typography } from "antd";
import type { Schemas } from "@/api/client";

export type DegradeReasonInput = Schemas["DegradeReason"] | string;

const LEVEL_COLORS: Record<number, string> = {
  0: "default",
  1: "blue",
  2: "orange",
  3: "red",
};

function reasonText(reason: DegradeReasonInput): string {
  if (typeof reason === "string") return reason;
  return `${reason.component}: ${reason.reason}`;
}

/** Compact display of the current degradation level plus its causes. */
export function DegradeBadge({ level, reasons = [] }: { level: number; reasons?: DegradeReasonInput[] }) {
  return (
    <div data-testid="degrade-badge" style={{ display: "flex", alignItems: "flex-start", gap: 8 }}>
      <Tag data-testid="degrade-level" color={LEVEL_COLORS[level] ?? "default"} style={{ marginInlineEnd: 0 }}>
        L{level}
      </Tag>
      {reasons.length > 0 ? (
        <ul data-testid="degrade-reasons" style={{ margin: 0, paddingLeft: 16 }}>
          {reasons.map((reason, index) => (
            <li key={`${reasonText(reason)}-${index}`}>
              <Typography.Text type="secondary">{reasonText(reason)}</Typography.Text>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

export default DegradeBadge;
