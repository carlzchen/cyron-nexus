/** Typed API client (planner-owned). Types come from contracts/ts/api.d.ts (make contracts). */
import { translateCurrent } from "@/i18n";
import { clearOidcSession, isOidcMode, readOidcSession, refreshOidcSession, saveOidcSession, type OidcSession } from "./oidc";
import createClient, { type Middleware } from "openapi-fetch";
import type { components, paths } from "@contracts/api";

export type Schemas = components["schemas"];

const TOKEN_KEY = "nexus.token";
export const auth = {
  get: (): string | null => isOidcMode() ? (readOidcSession()?.accessToken ?? null) : localStorage.getItem(TOKEN_KEY),
  set: (t: string): void => localStorage.setItem(TOKEN_KEY, t),
  setOidc: (s: OidcSession): void => saveOidcSession(s),
  clear: (): void => { localStorage.removeItem(TOKEN_KEY); clearOidcSession(); },
};

const requestIdentities = new WeakMap<Request, string>();
const authMiddleware: Middleware = {
  async onRequest({ request }) {
    if (isOidcMode()) {
      const session = readOidcSession();
      if (session?.refreshToken && session.expiresAt <= Date.now() + 30_000) {
        const refreshed = await refreshOidcSession();
        if (!refreshed) {
          const active = readOidcSession();
          if (active && (active.idToken !== session.idToken || active.accessToken !== session.accessToken)) throw new Error(translateCurrent("api.session_changed"));
          auth.clear();
          if (!location.pathname.startsWith("/login")) location.assign("/login");
          return request;
        }
      }
    }
    const t = auth.get();
    const identity = isOidcMode() ? readOidcSession()?.idToken : undefined;
    if (identity) requestIdentities.set(request, identity);
    if (t) request.headers.set("Authorization", `Bearer ${t}`);
    return request;
  },
  async onResponse({ response, request }) {
    if (response.status !== 401) return response;
    if (isOidcMode()) {
      const rejected = request.headers.get("Authorization");
      const current = readOidcSession();
      if (current && requestIdentities.get(request) !== current.idToken) return response;
      const refreshed = current && `Bearer ${current.accessToken}` !== rejected
        ? current : await refreshOidcSession();
      if (refreshed) {
        // Automatically replay only safe reads. A mutation may have been processed
        // by an intermediary before a 401 and must be retried explicitly by the user.
        if (request.method === "GET" || request.method === "HEAD") {
          const retry = new Request(request, { headers: new Headers(request.headers) });
          retry.headers.set("Authorization", `Bearer ${refreshed.accessToken}`);
          const result = await fetch(retry);
          if (result.status !== 401) return result;
        } else return response;
      }
    }
    const active = isOidcMode() ? readOidcSession() : null;
    if (active && `Bearer ${active.accessToken}` !== request.headers.get("Authorization")) return response;
    auth.clear();
    if (!location.pathname.startsWith("/login")) location.assign("/login");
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
