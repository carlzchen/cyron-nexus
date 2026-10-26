/** MSW fixtures and handlers for the system-health page (used only by its tests). */
import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";
import { meFixture } from "@/test/msw/handlers";
import { isLocalProvider } from "./format";
import type { ProviderQuota } from "./format";

export const LOCAL_MODEL_ID = "a0000000-0000-4000-8000-000000000001";
export const CLOUD_MODEL_ID = "a0000000-0000-4000-8000-000000000002";
export const EMBED_MODEL_ID = "a0000000-0000-4000-8000-000000000003";

export const QCC_PROVIDER = "qcc_mcp" as const;

export function meHandler(roles: Schemas["Role"][]) {
  return http.get("/api/v1/me", () => HttpResponse.json({ ...meFixture, roles }));
}

export function makeDegradeEvent(
  overrides: Partial<Schemas["DegradeEvent"]> = {},
): Schemas["DegradeEvent"] {
  return {
    level: 2,
    component: "qcc_mcp",
    reason: "企查查熔断",
    trigger: "auto",
    project_id: null,
    at: "2026-10-26T08:00:00Z",
    ...overrides,
  };
}

export function makeDegradeState(
  overrides: Partial<Schemas["DegradeState"]> = {},
): Schemas["DegradeState"] {
  return {
    level: 2,
    global_level: 2,
    org_level: 0,
    breakers: { qcc_mcp: "open", deepseek: "closed" },
    events: [makeDegradeEvent()],
    ...overrides,
  };
}

export function makeModelVersion(
  overrides: Partial<Schemas["ModelVersion"]> = {},
): Schemas["ModelVersion"] {
  return {
    id: LOCAL_MODEL_ID,
    code: "qwen2.5-14b-lora-v3",
    kind: "lora_adapter",
    provider: "vllm",
    model_name: "qwen2.5-14b-instruct",
    base_model_code: "qwen2.5-14b-instruct",
    adapter_object_key: null,
    quantization: "awq",
    context_budget_tokens: 32768,
    status: "available",
    metrics: {},
    created_at: "2026-10-20T08:00:00Z",
    ...overrides,
  };
}

export function localModel(overrides: Partial<Schemas["ModelVersion"]> = {}): Schemas["ModelVersion"] {
  return makeModelVersion(overrides);
}

export function cloudModel(overrides: Partial<Schemas["ModelVersion"]> = {}): Schemas["ModelVersion"] {
  return makeModelVersion({
    id: CLOUD_MODEL_ID,
    code: "deepseek-chat",
    kind: "base_chat",
    provider: "deepseek",
    model_name: "deepseek-chat",
    base_model_code: null,
    quantization: null,
    context_budget_tokens: 64000,
    ...overrides,
  });
}

export const defaultModels: Schemas["ModelVersion"][] = [
  localModel(),
  cloudModel(),
  makeModelVersion({
    id: EMBED_MODEL_ID,
    code: "bge-m3",
    kind: "embedding",
    provider: "model_server",
    model_name: "bge-m3",
    base_model_code: null,
    quantization: null,
    context_budget_tokens: 8192,
  }),
];

export function makeModelRoute(
  overrides: Partial<Schemas["ModelRoute"]> = {},
): Schemas["ModelRoute"] {
  return {
    purpose: "extract",
    data_class: "private",
    primary: localModel(),
    fallback: null,
    updated_at: "2026-10-25T08:00:00Z",
    ...overrides,
  };
}

export const defaultRoutes: Schemas["ModelRoute"][] = [
  makeModelRoute(),
  makeModelRoute({
    purpose: "qa",
    data_class: "public",
    primary: cloudModel(),
    fallback: localModel({ id: EMBED_MODEL_ID, code: "bge-m3" }),
  }),
];

export function makeProviderQuota(overrides: Partial<ProviderQuota> = {}): ProviderQuota {
  return {
    provider: QCC_PROVIDER,
    remaining: 10,
    quota: 100,
    used_today: 90,
    reset_at: "2026-10-27T00:00:00Z",
    degraded: true,
    ...overrides,
  };
}

export const defaultQuotas: ProviderQuota[] = [
  makeProviderQuota(),
  makeProviderQuota({
    provider: "akshare",
    remaining: 500,
    quota: 1000,
    used_today: 500,
    degraded: false,
  }),
  makeProviderQuota({
    provider: "gleif",
    remaining: 1000,
    quota: 1000,
    used_today: 0,
    degraded: false,
  }),
];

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

type SystemMockOptions = {
  degrade?: Partial<Schemas["DegradeState"]>;
  models?: Schemas["ModelVersion"][];
  routes?: Schemas["ModelRoute"][];
  quotas?: ProviderQuota[];
};

/**
 * Stateful mock for the system endpoints. PUT /system/degrade updates the
 * fixture so the page's post-mutation refetch observes the new level.
 */
export function createSystemMock(options: SystemMockOptions = {}) {
  const state = {
    degrade: makeDegradeState(options.degrade),
    models: [...(options.models ?? defaultModels)],
    routes: [...(options.routes ?? defaultRoutes)],
    quotas: [...(options.quotas ?? defaultQuotas)],
    degradeGets: 0,
    putBodies: [] as Schemas["DegradeStateUpdate"][],
    routePutBodies: [] as Schemas["ModelRouteUpdate"][],
    faultBodies: [] as Schemas["FaultInjectionCreate"][],
  };

  const handlers = [
    http.get("/api/v1/system/degrade", () => {
      state.degradeGets += 1;
      return HttpResponse.json(state.degrade);
    }),
    http.put("/api/v1/system/degrade", async ({ request }) => {
      const body = (await request.json()) as Schemas["DegradeStateUpdate"];
      state.putBodies.push(body);

      if (typeof body.reason !== "string" || body.reason.trim() === "") {
        return HttpResponse.json(
          makeProblem("VALIDATION_ERROR", 422, "reason 不能为空"),
          { status: 422 },
        );
      }

      const globalLevel = body.scope === "global" ? body.level : state.degrade.global_level;
      const orgLevel = body.scope === "org" ? body.level : state.degrade.org_level;
      const event = makeDegradeEvent({
        level: body.level,
        component: "manual",
        reason: body.reason,
        trigger: "manual",
        at: "2026-10-26T12:00:00Z",
      });
      state.degrade = {
        ...state.degrade,
        level: Math.max(globalLevel, orgLevel),
        global_level: globalLevel,
        org_level: orgLevel,
        events: [event, ...state.degrade.events],
      };
      return HttpResponse.json(state.degrade);
    }),
    http.get("/api/v1/system/models", () =>
      HttpResponse.json({
        items: state.models,
        page: 1,
        size: state.models.length,
        total: state.models.length,
      }),
    ),
    http.get("/api/v1/system/model-routes", () =>
      HttpResponse.json({ items: state.routes }),
    ),
    http.put("/api/v1/system/model-routes", async ({ request }) => {
      const body = (await request.json()) as Schemas["ModelRouteUpdate"];
      state.routePutBodies.push(body);

      const primary = state.models.find((model) => model.id === body.primary_model_id);
      if (primary === undefined) {
        return HttpResponse.json(
          makeProblem("MODEL_VERSION_NOT_FOUND", 404, "找不到 primary 模型版本"),
          { status: 404 },
        );
      }
      if (body.data_class === "private" && !isLocalProvider(primary.provider)) {
        return HttpResponse.json(
          makeProblem("VALIDATION_ERROR", 422, "private 路由只能指向本地模型"),
          { status: 422 },
        );
      }

      const index = state.routes.findIndex(
        (route) => route.purpose === body.purpose && route.data_class === body.data_class,
      );
      if (index < 0) {
        return HttpResponse.json(
          makeProblem("MODEL_VERSION_NOT_FOUND", 404, "找不到模型路由"),
          { status: 404 },
        );
      }

      const fallback =
        body.fallback_model_id == null
          ? null
          : (state.models.find((model) => model.id === body.fallback_model_id) ?? null);
      const updated: Schemas["ModelRoute"] = {
        ...state.routes[index],
        primary,
        fallback,
        updated_at: "2026-10-26T12:00:00Z",
      };
      state.routes[index] = updated;
      return HttpResponse.json(updated);
    }),
    http.post("/api/v1/system/fault-injections", async ({ request }) => {
      const body = (await request.json()) as Schemas["FaultInjectionCreate"];
      state.faultBodies.push(body);
      return HttpResponse.json(
        {
          id: "a0000000-0000-4000-8000-000000000099",
          component: body.component,
          mode: body.mode,
          params: body.params ?? {},
          active_until: "2026-10-26T13:00:00Z",
          created_at: "2026-10-26T12:00:00Z",
        } satisfies Schemas["FaultInjection"],
        { status: 201 },
      );
    }),
    http.get("/internal/registry/quota", () =>
      HttpResponse.json({ providers: state.quotas } satisfies { providers: ProviderQuota[] }),
    ),
  ];

  return {
    get degrade() {
      return state.degrade;
    },
    get models() {
      return state.models;
    },
    get routes() {
      return state.routes;
    },
    get quotas() {
      return state.quotas;
    },
    get degradeGets() {
      return state.degradeGets;
    },
    get putBodies() {
      return state.putBodies;
    },
    get routePutBodies() {
      return state.routePutBodies;
    },
    get faultBodies() {
      return state.faultBodies;
    },
    handlers,
  };
}
