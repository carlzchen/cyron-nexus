/** MSW fixtures and handlers for the settings page (used only by this page's tests). */
import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";
import { meFixture } from "@/test/msw/handlers";

export function meHandler(roles: Schemas["Role"][]) {
  return http.get("/api/v1/me", () => HttpResponse.json({ ...meFixture, roles }));
}

export function makeSettings(
  overrides: Partial<Schemas["OrgSettings"]> = {},
): Schemas["OrgSettings"] {
  return {
    allow_cloud_llm_for_private: false,
    private_retention_days: 180,
    rule_threshold_overrides: { "CN-01": { min_ratio: "0.05" } },
    updated_at: "2026-10-25T08:00:00Z",
    ...overrides,
  };
}

export function auditId(index: number): string {
  return `a0000000-0000-4000-8000-${String(index).padStart(12, "0")}`;
}

export function makeAuditLog(
  overrides: Partial<Schemas["AuditLog"]> = {},
): Schemas["AuditLog"] {
  return {
    id: auditId(1),
    actor: "org-admin",
    action: "allow_cloud_llm_for_private",
    target_type: "org_settings",
    target_id: null,
    result: "ok",
    detail: {},
    trace_id: "0123456789abcdef0123456789abcdef",
    created_at: "2026-10-25T08:30:00Z",
    ...overrides,
  };
}

/** A deterministic, already-descending-friendly audit log set for pagination tests. */
export function makeAuditLogs(count: number, deniedCount: number): Schemas["AuditLog"][] {
  const start = Date.UTC(2026, 9, 26, 0, 0, 0);
  return Array.from({ length: count }, (_value, index) =>
    makeAuditLog({
      id: auditId(index),
      actor: `actor-${index}`,
      action: `audit-action-${index}`,
      result: index < deniedCount ? "denied" : "ok",
      trace_id: `trace-${String(index).padStart(12, "0")}`,
      created_at: new Date(start + index * 1000).toISOString(),
    }),
  );
}

export function makeProblem(
  code: Schemas["ErrorCode"],
  status: number,
  detail: string,
): Schemas["Problem"] {
  return {
    type: `https://nexus.local/errors/${code.toLowerCase()}`,
    title: code,
    status,
    code,
    detail,
    trace_id: "0123456789abcdef0123456789abcdef",
  };
}

type AuditLogPage = Schemas["AuditLogPage"];

/**
 * Stateful mock for the three settings endpoints. The PATCH handler mimics the
 * gateway's audit behaviour so AC1 can assert that the new row appears without
 * fabricating it in the component.
 */
export function createSettingsMock(
  options: { settings?: Partial<Schemas["OrgSettings"]>; logs?: Schemas["AuditLog"][] } = {},
) {
  const state = {
    settings: makeSettings(options.settings),
    logs: [...(options.logs ?? [])],
    patchBodies: [] as Schemas["OrgSettingsUpdate"][],
    auditRequests: [] as URLSearchParams[],
  };

  const handlers: ReturnType<typeof http.get>[] = [
    http.get("/api/v1/org/settings", () => HttpResponse.json(state.settings)),
    http.patch("/api/v1/org/settings", async ({ request }) => {
      const body = (await request.json()) as Schemas["OrgSettingsUpdate"];
      state.patchBodies.push(body);

      if (typeof body.reason !== "string" || body.reason.trim() === "") {
        return HttpResponse.json(
          makeProblem("VALIDATION_ERROR", 422, "reason 不能为空"),
          { status: 422 },
        );
      }

      const previousCloud = state.settings.allow_cloud_llm_for_private;
      const next: Schemas["OrgSettings"] = {
        ...state.settings,
        updated_at: new Date(Date.UTC(2026, 9, 26, 12, 0, state.patchBodies.length)).toISOString(),
      };
      if (body.allow_cloud_llm_for_private !== undefined) {
        next.allow_cloud_llm_for_private = body.allow_cloud_llm_for_private;
      }
      if (body.private_retention_days !== undefined) {
        next.private_retention_days = body.private_retention_days;
      }
      if (body.rule_threshold_overrides !== undefined) {
        next.rule_threshold_overrides = body.rule_threshold_overrides;
      }
      state.settings = next;

      if (
        body.allow_cloud_llm_for_private !== undefined &&
        body.allow_cloud_llm_for_private !== previousCloud
      ) {
        state.logs.unshift(
          makeAuditLog({
            id: auditId(9000 + state.patchBodies.length),
            action: "allow_cloud_llm_for_private",
            actor: "org-admin",
            target_id: meFixture.org.id,
            detail: {
              from: previousCloud,
              to: body.allow_cloud_llm_for_private,
              reason: body.reason,
            },
            trace_id: "fedcba9876543210fedcba9876543210",
            created_at: next.updated_at,
          }),
        );
      }

      return HttpResponse.json(next);
    }),
    http.get("/api/v1/org/audit-logs", ({ request }) => {
      const url = new URL(request.url);
      state.auditRequests.push(new URLSearchParams(url.searchParams));

      const action = url.searchParams.get("action");
      const result = url.searchParams.get("result");
      const fromTime = url.searchParams.get("from_time");
      const toTime = url.searchParams.get("to_time");
      const page = Number(url.searchParams.get("page") ?? "1");
      const size = Number(url.searchParams.get("size") ?? "20");

      const fromMs = fromTime === null ? null : new Date(fromTime).getTime();
      const toMs = toTime === null ? null : new Date(toTime).getTime();

      const filtered = state.logs
        .filter((log) => {
          if (action !== null && log.action !== action) return false;
          if (result !== null && log.result !== result) return false;
          const created = new Date(log.created_at).getTime();
          if (fromMs !== null && !Number.isNaN(fromMs) && created < fromMs) return false;
          if (toMs !== null && !Number.isNaN(toMs) && created > toMs) return false;
          return true;
        })
        .sort((left, right) => right.created_at.localeCompare(left.created_at));

      const body: AuditLogPage = {
        items: filtered.slice((page - 1) * size, page * size),
        page,
        size,
        total: filtered.length,
      };
      return HttpResponse.json(body);
    }),
  ];

  return {
    get settings() {
      return state.settings;
    },
    get logs() {
      return state.logs;
    },
    get patchBodies() {
      return state.patchBodies;
    },
    get auditRequests() {
      return state.auditRequests;
    },
    handlers,
  };
}
