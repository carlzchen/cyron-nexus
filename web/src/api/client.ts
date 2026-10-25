/** Typed API client (planner-owned). Types come from contracts/ts/api.d.ts (make contracts). */
import createClient, { type Middleware } from "openapi-fetch";
import type { components, paths } from "@contracts/api";

export type Schemas = components["schemas"];

const TOKEN_KEY = "nexus.token";
export const auth = {
  get: (): string | null => localStorage.getItem(TOKEN_KEY),
  set: (t: string): void => localStorage.setItem(TOKEN_KEY, t),
  clear: (): void => localStorage.removeItem(TOKEN_KEY),
};

const authMiddleware: Middleware = {
  onRequest({ request }) {
    const t = auth.get();
    if (t) request.headers.set("Authorization", `Bearer ${t}`);
    return request;
  },
  onResponse({ response }) {
    if (response.status === 401) {
      auth.clear();
      if (!location.pathname.startsWith("/login")) location.assign("/login");
    }
    return response;
  },
};

export const api = createClient<paths>({ baseUrl: "/api/v1" });
api.use(authMiddleware);

/** Throw the problem+json body so React Query surfaces it as error. */
export function unwrap<T>(r: { data?: T; error?: unknown }): T {
  if (r.error !== undefined) throw r.error;
  return r.data as T;
}
