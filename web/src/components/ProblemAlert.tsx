import { Alert, Typography } from "antd";
import type { Schemas } from "@/api/client";

type ProblemLike = Partial<Schemas["Problem"]> & { message?: unknown };

function isProblem(value: unknown): value is Schemas["Problem"] {
  return (
    typeof value === "object" &&
    value !== null &&
    typeof (value as { code?: unknown }).code === "string" &&
    typeof (value as { trace_id?: unknown }).trace_id === "string"
  );
}

function fallbackMessage(error: unknown): string {
  if (error instanceof Error) return error.message;
  if (typeof error === "object" && error !== null) {
    const message = (error as ProblemLike).message;
    if (typeof message === "string" && message.length > 0) return message;
  }
  return String(error);
}

/** Render an RFC 9457 problem+json error returned by the gateway. */
export function ProblemAlert({ error }: { error?: unknown }) {
  if (error === undefined || error === null) return null;

  if (!isProblem(error)) {
    return <Alert data-testid="problem-alert" type="error" showIcon message={fallbackMessage(error)} />;
  }

  return (
    <Alert
      data-testid="problem-alert"
      type="error"
      showIcon
      message={
        <span data-testid="problem-code" style={{ fontWeight: 600 }}>
          {error.code}
        </span>
      }
      description={
        <div>
          {error.detail ? <div data-testid="problem-detail">{error.detail}</div> : null}
          <div data-testid="problem-trace">
            <Typography.Text type="secondary">trace_id: {error.trace_id}</Typography.Text>
          </div>
          {error.errors && error.errors.length > 0 ? (
            <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
              {error.errors.map((item, index) => (
                <li key={`${item.loc.join(".")}-${index}`}>
                  {item.loc.join(".")}: {item.msg}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      }
    />
  );
}

export default ProblemAlert;
