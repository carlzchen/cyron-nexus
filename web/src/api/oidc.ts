/// <reference types="vite/client" />
import { translateCurrent } from "@/i18n";
/** Keycloak public-client authorization-code flow. No credentials are accepted from a URL. */
const PENDING = "nexus.oidc.pending";
const SESSION = "nexus.oidc.session";
const LOGIN_TTL = 5 * 60_000;
export type OidcSession = {
  accessToken: string; idToken: string; expiresAt: number; refreshToken?: string;
  issuer: string; clientId: string; logoutEndpoint: string;
};
type Config = { issuer: string; clientId: string; redirectUri: string };
type Transaction = Config & { state: string; nonce: string; verifier: string; createdAt: number };
type Discovery = { issuer: string; authorization_endpoint: string; token_endpoint: string; jwks_uri: string; end_session_endpoint?: string };

export function isOidcMode(): boolean {
  // A production build must not silently expose the development token entry.
  return (import.meta.env.VITE_AUTH_MODE ?? (import.meta.env.PROD ? "oidc" : "dev")) !== "dev";
}
function trustedUrl(value: string): URL {
  const u = new URL(value);
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(u.hostname);
  if ((u.protocol !== "https:" && !(u.protocol === "http:" && loopback)) || u.username || u.password || u.hash || u.search) {
    throw new Error(translateCurrent("api.oidc_https"));
  }
  return u;
}
function config(): Config {
  const issuer = (import.meta.env.VITE_OIDC_ISSUER ?? "").replace(/\/$/, "");
  const clientId = import.meta.env.VITE_OIDC_CLIENT_ID ?? "nexus-web";
  if (!issuer || !clientId) throw new Error(translateCurrent("api.oidc_missing_config"));
  trustedUrl(issuer);
  return { issuer, clientId, redirectUri: `${location.origin}/login/callback` };
}
async function json(url: string, init?: RequestInit): Promise<Record<string, unknown>> {
  try {
    const response = await fetch(url, { ...init, redirect: "error", cache: "no-store", signal: AbortSignal.timeout(15_000) });
    if (!response.ok) throw new Error();
    const body: unknown = await response.json();
    if (typeof body !== "object" || body === null || Array.isArray(body)) throw new Error();
    return body as Record<string, unknown>;
  } catch (cause) { throw new Error(translateCurrent("api.oidc_unavailable"), { cause }); }
}
async function discover(c: Config): Promise<Discovery> {
  const d = await json(`${c.issuer}/.well-known/openid-configuration`);
  if (d.issuer !== c.issuer) throw new Error(translateCurrent("api.oidc_issuer_mismatch"));
  for (const name of ["authorization_endpoint", "token_endpoint", "jwks_uri", "end_session_endpoint"]) {
    const value = d[name];
    if (name === "end_session_endpoint" && value === undefined) continue;
    if (typeof value !== "string" || trustedUrl(value).origin !== trustedUrl(c.issuer).origin) {
      throw new Error(translateCurrent("api.oidc_untrusted_endpoint"));
    }
  }
  return d as unknown as Discovery;
}
function base64url(bytes: Uint8Array): string {
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function random(): string { return base64url(crypto.getRandomValues(new Uint8Array(32))); }
function bytes(value: string): Uint8Array {
  return Uint8Array.from(atob(value.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0));
}
function claims(part: string): Record<string, unknown> {
  const v: unknown = JSON.parse(new TextDecoder().decode(bytes(part)));
  if (typeof v !== "object" || !v || Array.isArray(v)) throw new Error();
  return v as Record<string, unknown>;
}

export async function prepareOidcLogin(): Promise<string> {
  sessionStorage.removeItem(PENDING);
  const c = config();
  const d = await discover(c);
  const transaction: Transaction = { ...c, state: random(), nonce: random(), verifier: random(), createdAt: Date.now() };
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(transaction.verifier));
  const url = new URL(d.authorization_endpoint);
  url.search = new URLSearchParams({ client_id: c.clientId, redirect_uri: c.redirectUri, response_type: "code",
    scope: "openid profile email", state: transaction.state, nonce: transaction.nonce,
    code_challenge: base64url(new Uint8Array(digest)), code_challenge_method: "S256" }).toString();
  sessionStorage.setItem(PENDING, JSON.stringify(transaction));
  return url.href;
}
async function validateIdToken(token: string, t: Transaction, d: Discovery): Promise<number> {
  try {
    const parts = token.split(".");
    if (parts.length !== 3) throw new Error();
    const header = claims(parts[0]), body = claims(parts[1]);
    if (header.alg !== "RS256" || typeof header.kid !== "string") throw new Error();
    const jwks = await json(d.jwks_uri);
    if (!Array.isArray(jwks.keys)) throw new Error();
    const keys = jwks.keys.filter((k: JsonWebKey & { kid?: string }) => k.kid === header.kid && k.kty === "RSA" && (!k.alg || k.alg === "RS256") && (!k.use || k.use === "sig"));
    if (keys.length !== 1) throw new Error();
    const key = await crypto.subtle.importKey("jwk", keys[0], { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["verify"]);
    if (!await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, bytes(parts[2]) as BufferSource, new TextEncoder().encode(`${parts[0]}.${parts[1]}`))) throw new Error();
    const now = Date.now() / 1000;
    const audiences = typeof body.aud === "string" ? [body.aud] : body.aud;
    if (body.iss !== t.issuer || !Array.isArray(audiences) || !audiences.includes(t.clientId)
      || (audiences.length > 1 && body.azp !== t.clientId) || (body.azp !== undefined && body.azp !== t.clientId)
      || body.nonce !== t.nonce || typeof body.sub !== "string" || !body.sub
      || typeof body.exp !== "number" || !Number.isFinite(body.exp) || body.exp <= now
      || typeof body.iat !== "number" || !Number.isFinite(body.iat) || body.iat > now + 60
      || (body.nbf !== undefined && (typeof body.nbf !== "number" || body.nbf > now + 60))) throw new Error();
    return body.exp * 1000;
  } catch { throw new Error(translateCurrent("api.oidc_verify_failed")); }
}
export async function completeOidcLogin(search: string): Promise<OidcSession> {
  const raw = sessionStorage.getItem(PENDING);
  // Consume before the first await: failed exchanges and concurrent replays are not reusable.
  sessionStorage.removeItem(PENDING);
  clearOidcSession();
  try {
    const c = config();
    if (!raw) throw new Error();
    const t: Transaction = JSON.parse(raw);
    const q = new URLSearchParams(search);
    if (q.has("error") || q.getAll("code").length !== 1 || q.getAll("state").length !== 1 || !q.get("code")
      || !t.state || q.get("state") !== t.state || t.issuer !== c.issuer || t.clientId !== c.clientId || t.redirectUri !== c.redirectUri
      || !/^[A-Za-z0-9_-]{43,128}$/.test(t.verifier) || typeof t.nonce !== "string" || !t.nonce
      || !Number.isFinite(t.createdAt) || Date.now() < t.createdAt || Date.now() - t.createdAt > LOGIN_TTL) throw new Error();
    const d = await discover(c);
    const tokens = await json(d.token_endpoint, { method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ grant_type: "authorization_code", client_id: c.clientId, code: q.get("code")!, redirect_uri: c.redirectUri, code_verifier: t.verifier }) });
    if (typeof tokens.access_token !== "string" || !tokens.access_token || typeof tokens.id_token !== "string"
      || typeof tokens.token_type !== "string" || tokens.token_type.toLowerCase() !== "bearer"
      || typeof tokens.expires_in !== "number" || !Number.isFinite(tokens.expires_in) || tokens.expires_in <= 0) throw new Error();
    const idExpiry = await validateIdToken(tokens.id_token, t, d);
    return { accessToken: tokens.access_token, idToken: tokens.id_token, issuer: c.issuer, clientId: c.clientId,
      expiresAt: Math.min(idExpiry, Date.now() + tokens.expires_in * 1000),
      refreshToken: typeof tokens.refresh_token === "string" && tokens.refresh_token ? tokens.refresh_token : undefined,
      logoutEndpoint: d.end_session_endpoint ?? "" };
  } catch { throw new Error(translateCurrent("api.oidc_incomplete")); }
}
export function saveOidcSession(session: OidcSession): void {
  localStorage.removeItem("nexus.token");
  sessionStorage.setItem(SESSION, JSON.stringify(session));
}
export function readOidcSession(): OidcSession | null {
  try {
    const raw = sessionStorage.getItem(SESSION);
    if (!raw) return null;
    const s: OidcSession = JSON.parse(raw), c = config();
    if (!s.accessToken || !s.idToken || s.issuer !== c.issuer || s.clientId !== c.clientId
      || (s.refreshToken !== undefined && (typeof s.refreshToken !== "string" || !s.refreshToken))
      || !Number.isFinite(s.expiresAt) || (s.expiresAt <= Date.now() && !s.refreshToken)) throw new Error();
    return s;
  } catch { clearOidcSession(); return null; }
}
let sessionGeneration = 0;
let refreshInFlight: Promise<OidcSession | null> | null = null;

/** Single-flight refresh; never resurrect a session after logout or a new login. */
export function refreshOidcSession(): Promise<OidcSession | null> {
  if (refreshInFlight) return refreshInFlight;
  const current = readOidcSession();
  if (!current?.refreshToken) return Promise.resolve(null);
  const generation = sessionGeneration;
  const promise = (async () => {
    try {
      const c = config();
      const d = await discover(c);
      const tokens = await json(d.token_endpoint, {
        method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({ grant_type: "refresh_token", client_id: c.clientId, refresh_token: current.refreshToken! }),
      });
      if (typeof tokens.access_token !== "string" || !tokens.access_token
        || typeof tokens.token_type !== "string" || tokens.token_type.toLowerCase() !== "bearer"
        || typeof tokens.expires_in !== "number" || !Number.isFinite(tokens.expires_in) || tokens.expires_in <= 0
        || (tokens.refresh_token !== undefined && (typeof tokens.refresh_token !== "string" || !tokens.refresh_token))) throw new Error();
      const stored = readOidcSession();
      if (generation !== sessionGeneration || !stored || stored.refreshToken !== current.refreshToken || stored.accessToken !== current.accessToken) return null;
      const updated: OidcSession = { ...current, accessToken: tokens.access_token,
        refreshToken: typeof tokens.refresh_token === "string" ? tokens.refresh_token : current.refreshToken,
        expiresAt: Date.now() + tokens.expires_in * 1000 };
      saveOidcSession(updated);
      return updated;
    } catch {
      if (generation === sessionGeneration) clearOidcSession();
      return null;
    }
  })();
  refreshInFlight = promise;
  void promise.finally(() => { if (refreshInFlight === promise) refreshInFlight = null; });
  return promise;
}
export function clearOidcSession(): void { sessionGeneration++; refreshInFlight = null; sessionStorage.removeItem(SESSION); sessionStorage.removeItem(PENDING); }
export function submitOidcLogout(session: OidcSession): void {
  clearOidcSession(); sessionStorage.removeItem(PENDING); localStorage.removeItem("nexus.token");
  if (!session.logoutEndpoint || trustedUrl(session.logoutEndpoint).origin !== trustedUrl(session.issuer).origin) {
    location.assign("/login"); return;
  }
  // POST avoids putting even the ID-token hint into browser history or URL logs.
  const form = document.createElement("form");
  form.method = "POST"; form.action = session.logoutEndpoint;
  for (const [name, value] of Object.entries({ id_token_hint: session.idToken, client_id: session.clientId, post_logout_redirect_uri: `${location.origin}/login` })) {
    const input = document.createElement("input"); input.type = "hidden"; input.name = name; input.value = value; form.append(input);
  }
  document.body.append(form); form.submit(); form.remove();
}
