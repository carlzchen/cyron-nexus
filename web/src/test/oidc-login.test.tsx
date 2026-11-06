import { webcrypto } from "node:crypto";
import { transferableAbortController } from "node:util";
import { StrictMode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter } from "react-router-dom";
import { AppRoutes } from "@/App";
import { api, auth } from "@/api/client";
import { clearOidcSession, completeOidcLogin, prepareOidcLogin, readOidcSession, refreshOidcSession, saveOidcSession, submitOidcLogout } from "@/api/oidc";
import { server } from "./msw/server";
const issuer="https://identity.example/realms/nexus", clientId="nexus-web";
let pair: webcrypto.CryptoKeyPair, jwk:JsonWebKey, url:URL;
let calls=0, broken=false, forged=false;
let overrides:Record<string,unknown>={};
const encode=(v:unknown)=>Buffer.from(JSON.stringify(v)).toString("base64url");
async function signed() {
 const h=encode({alg:"RS256",kid:"test-key"});
 const p=encode({iss:issuer,aud:clientId,sub:"u1",iat:Math.floor(Date.now()/1000),exp:Math.floor(Date.now()/1000)+300,nonce:url.searchParams.get("nonce"),...overrides});
 const s=await webcrypto.subtle.sign("RSASSA-PKCS1-v1_5",pair.privateKey,new TextEncoder().encode(`${h}.${p}`));
 return `${h}.${p}.${forged?"AA":Buffer.from(s).toString("base64url")}`;
}
function mount(path:string) { render(<StrictMode><QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter initialEntries={[path]}><AppRoutes /></MemoryRouter></QueryClientProvider></StrictMode>); }
beforeAll(async()=>{
 vi.stubGlobal("crypto",webcrypto);
 vi.stubGlobal("AbortSignal",transferableAbortController().signal.constructor);
 pair=await webcrypto.subtle.generateKey({name:"RSASSA-PKCS1-v1_5",modulusLength:2048,publicExponent:new Uint8Array([1,0,1]),hash:"SHA-256"},true,["sign","verify"]);
 jwk=await webcrypto.subtle.exportKey("jwk",pair.publicKey);
});
afterAll(()=>vi.unstubAllGlobals());
beforeEach(()=>{
 sessionStorage.clear(); calls=0;broken=false;forged=false;overrides={};
 vi.stubEnv("VITE_AUTH_MODE","oidc"); vi.stubEnv("VITE_OIDC_ISSUER",issuer); vi.stubEnv("VITE_OIDC_CLIENT_ID",clientId);
 server.use(
  http.get(`${issuer}/.well-known/openid-configuration`,()=>HttpResponse.json({issuer,authorization_endpoint:`${issuer}/auth`,token_endpoint:`${issuer}/token`,jwks_uri:`${issuer}/certs`,end_session_endpoint:`${issuer}/logout`})),
  http.get(`${issuer}/certs`,()=>HttpResponse.json({keys:[{...jwk,kid:"test-key",alg:"RS256",use:"sig"}]})),
  http.post(`${issuer}/token`,async({request})=>{
   calls++; const b=new URLSearchParams(await request.text());
   expect(b.get("grant_type")).toBe("authorization_code"); expect(b.get("client_id")).toBe(clientId);
   expect(b.get("code_verifier")).toMatch(/^[\w-]{43,128}$/);
   const challenge=await webcrypto.subtle.digest("SHA-256",new TextEncoder().encode(b.get("code_verifier")!));
   expect(Buffer.from(challenge).toString("base64url")).toBe(url.searchParams.get("code_challenge")); expect(b.get("redirect_uri")).toBe(`${location.origin}/login/callback`);
   return broken?HttpResponse.json({error:"invalid_grant"},{status:400}):HttpResponse.json({access_token:"access-token",id_token:await signed(),token_type:"Bearer",expires_in:300});
  }),
 );
});
afterEach(()=>{vi.unstubAllEnvs();vi.restoreAllMocks();sessionStorage.clear();});
async function begin(){url=new URL(await prepareOidcLogin());}
function callback(state=url.searchParams.get("state")!){return `?code=one-use&state=${encodeURIComponent(state)}`;}
test("AC1: S256, unique state/nonce and no persistent credentials",async()=>{
 await begin();expect(url.searchParams.get("response_type")).toBe("code");expect(url.searchParams.get("scope")).toContain("openid");expect(url.searchParams.get("code_challenge_method")).toBe("S256");
 expect(url.searchParams.get("state")).toMatch(/^[\w-]{43,}$/);expect(url.searchParams.get("nonce")).toMatch(/^[\w-]{43,}$/);
 const old=url.href;await begin();expect(url.href).not.toBe(old);expect(localStorage.length).toBe(0);
});
test("AC1: signed callback creates an expiring tab session; replay is rejected",async()=>{
 await begin();saveOidcSession(await completeOidcLogin(callback()));expect(readOidcSession()?.accessToken).toBe("access-token");expect(localStorage.getItem("nexus.token")).toBeNull();
 await expect(completeOidcLogin(callback())).rejects.toThrow();expect(calls).toBe(1);
});
test.each(["incorrect",""])("AC2: state %j rejects before exchange",async state=>{await begin();await expect(completeOidcLogin(callback(state))).rejects.toThrow();expect(calls).toBe(0);});
test.each([{nonce:"wrong"},{iss:"https://attacker.example"},{aud:"other"},{exp:1},{sub:""},{iat:9999999999},{aud:[clientId,"other"],azp:"other"}])("AC2: invalid signed claims %j",async claims=>{
 await begin();overrides=claims;await expect(completeOidcLogin(callback())).rejects.toThrow();expect(readOidcSession()).toBeNull();
});
test("AC2: signature is actually verified",async()=>{await begin();forged=true;await expect(completeOidcLogin(callback())).rejects.toThrow();});
test("AC2: exchange failure consumes verifier",async()=>{await begin();broken=true;await expect(completeOidcLogin(callback())).rejects.toThrow();broken=false;await expect(completeOidcLogin(callback())).rejects.toThrow();expect(calls).toBe(1);});
test("AC2: cancellation clears pending login",async()=>{await begin();await expect(completeOidcLogin(`?error=access_denied&state=${url.searchParams.get("state")}`)).rejects.toThrow();await expect(completeOidcLogin(callback())).rejects.toThrow();expect(calls).toBe(0);});
test("AC2: missing or stale transaction rejects",async()=>{
 await expect(completeOidcLogin("?code=x&state=x")).rejects.toThrow();await begin();const now=Date.now();vi.spyOn(Date,"now").mockReturnValue(now+601000);await expect(completeOidcLogin(callback())).rejects.toThrow();expect(calls).toBe(0);
});
test("AC2: configuration failure has no dev fallback",async()=>{
 vi.stubEnv("VITE_OIDC_ISSUER","");mount("/login");await userEvent.click(await screen.findByRole("button",{name:"企业账号登录"}));expect(await screen.findByRole("alert")).toHaveTextContent("配置");expect(screen.queryByTestId("login-token")).not.toBeInTheDocument();
});
test("AC2: discovery cannot redirect credentials to a foreign origin",async()=>{
 server.use(http.get(`${issuer}/.well-known/openid-configuration`,()=>HttpResponse.json({issuer,authorization_endpoint:`${issuer}/auth`,token_endpoint:"https://attacker.example/token",jwks_uri:`${issuer}/certs`})));
 await expect(prepareOidcLogin()).rejects.toThrow();
});
test("expiry clears credentials",async()=>{await begin();const s=await completeOidcLogin(callback());saveOidcSession(s);vi.spyOn(Date,"now").mockReturnValue(s.expiresAt+1);expect(auth.get()).toBeNull();expect(readOidcSession()).toBeNull();});
test("OIDC ignores old development tokens",()=>{localStorage.setItem("nexus.token","old");expect(auth.get()).toBeNull();});
test("logout clears credentials and submits token only in POST body",async()=>{
 await begin();const s=await completeOidcLogin(callback());saveOidcSession(s);
 const submit=vi.spyOn(HTMLFormElement.prototype,"submit").mockImplementation(function(this:HTMLFormElement){expect(this.method).toBe("post");expect(this.action).not.toContain(s.idToken);expect(new FormData(this).get("id_token_hint")).toBe(s.idToken);});
 submitOidcLogout(s);expect(submit).toHaveBeenCalledOnce();expect(readOidcSession()).toBeNull();
});
test("StrictMode callback exchanges once, clears URL and rejects app access failure",async()=>{
 await begin();window.history.replaceState({},"",`/login/callback${callback()}`);server.use(http.get("/api/v1/me",()=>HttpResponse.json({code:"UNAUTHORIZED"},{status:403})));
 mount(`/login/callback${callback()}`);expect(await screen.findByRole("alert")).toHaveTextContent("登录");expect(calls).toBe(1);expect(location.search).toBe("");expect(readOidcSession()).toBeNull();
});
test("AC3: explicit dev mode retains original debug entry",async()=>{vi.stubEnv("VITE_AUTH_MODE","dev");mount("/login");expect(await screen.findByTestId("login-token")).toBeInTheDocument();expect(screen.queryByRole("button",{name:"企业账号登录"})).not.toBeInTheDocument();});

test("AC1: successful browser callback enters the home page without manual credentials",async()=>{
 await begin();
 server.use(http.get("/api/v1/projects",()=>HttpResponse.json({items:[],total:0,page:1,size:20})));
 mount(`/login/callback${callback()}`);
 expect(await screen.findByTestId("page-home")).toBeInTheDocument();
 expect(auth.get()).toBe("access-token");expect(calls).toBe(1);
});
test("401 clears OIDC credentials",async()=>{
 await begin();saveOidcSession(await completeOidcLogin(callback()));
 window.history.replaceState({},"","/login");
 server.use(http.get("/api/v1/me",()=>HttpResponse.json({code:"TOKEN_EXPIRED"},{status:401})));
 await api.GET("/me");expect(auth.get()).toBeNull();expect(readOidcSession()).toBeNull();
});
test("duplicate callback code or state is rejected",async()=>{
 await begin();await expect(completeOidcLogin(`${callback()}&code=second`)).rejects.toThrow();expect(calls).toBe(0);
});
test("non-loopback HTTP identity configuration is rejected",async()=>{
 vi.stubEnv("VITE_OIDC_ISSUER","http://identity.example/realms/nexus");
 await expect(prepareOidcLogin()).rejects.toThrow();
});


test("expired session refreshes once for concurrent API reads and rotates the refresh token", async () => {
 await begin(); const session=await completeOidcLogin(callback());
 saveOidcSession({...session,refreshToken:"refresh-1",expiresAt:Date.now()-1});
 let refreshCalls=0; const seen:string[]=[];
 server.use(http.post(`${issuer}/token`,async ({request})=>{
  const form=new URLSearchParams(await request.text()); expect(form.get("grant_type")).toBe("refresh_token"); expect(form.get("refresh_token")).toBe("refresh-1");
  refreshCalls++; return HttpResponse.json({access_token:"access-2",refresh_token:"refresh-2",token_type:"Bearer",expires_in:300});
 }), http.get("/api/v1/me",({request})=>{seen.push(request.headers.get("Authorization") ?? "");return HttpResponse.json({user_id:"u"});}));
 const results=await Promise.all([api.GET("/me"),api.GET("/me"),api.GET("/me")]);
 expect(results.every(x=>x.response.status===200)).toBe(true);expect(refreshCalls).toBe(1);
 expect(seen).toEqual(["Bearer access-2","Bearer access-2","Bearer access-2"]);expect(readOidcSession()?.refreshToken).toBe("refresh-2");
});

test("401 refreshes and retries a safe read", async () => {
 await begin();const session=await completeOidcLogin(callback());saveOidcSession({...session,refreshToken:"refresh-1"});
 let reads=0,refreshes=0;
 server.use(http.post(`${issuer}/token`,()=>{refreshes++;return HttpResponse.json({access_token:"access-2",refresh_token:"refresh-2",token_type:"Bearer",expires_in:300});}),
 http.get("/api/v1/me",({request})=>{reads++;return request.headers.get("Authorization")==="Bearer access-2"?HttpResponse.json({user_id:"u"}):HttpResponse.json({code:"TOKEN_EXPIRED"},{status:401});}));
 const result=await api.GET("/me");expect(result.response.status).toBe(200);expect(reads).toBe(2);expect(refreshes).toBe(1);
});

test("401 never automatically replays a mutation", async () => {
 await begin();const session=await completeOidcLogin(callback());saveOidcSession({...session,refreshToken:"refresh-1"});
 let writes=0;
 server.use(http.post(`${issuer}/token`,()=>HttpResponse.json({access_token:"access-2",token_type:"Bearer",expires_in:300})),
 http.post("/api/v1/kyb/projects",()=>{writes++;return HttpResponse.json({code:"TOKEN_EXPIRED"},{status:401});}));
 const result=await api.POST("/kyb/projects",{body:{uscc:"91110108777062155P",group_id:"00000000-0000-4000-8000-000000000001"}});
 expect(result.response.status).toBe(401);expect(writes).toBe(1);expect(readOidcSession()?.accessToken).toBe("access-2");
});

test("refresh failure clears the session", async () => {
 await begin();const session=await completeOidcLogin(callback());saveOidcSession({...session,refreshToken:"bad",expiresAt:Date.now()-1});
 server.use(http.post(`${issuer}/token`,()=>HttpResponse.json({error:"invalid_grant"},{status:400})));
 expect(await refreshOidcSession()).toBeNull();expect(readOidcSession()).toBeNull();
});

test("logout during refresh cannot restore the old session", async () => {
 await begin();const session=await completeOidcLogin(callback());saveOidcSession({...session,refreshToken:"refresh-1"});
 let release!:()=>void;let started!:()=>void;const ready=new Promise<void>(resolve=>{started=resolve});const gate=new Promise<void>(resolve=>{release=resolve});
 server.use(http.post(`${issuer}/token`,async()=>{started();await gate;return HttpResponse.json({access_token:"access-2",refresh_token:"refresh-2",token_type:"Bearer",expires_in:300});}));
 const pending=refreshOidcSession();await ready;clearOidcSession();release();expect(await pending).toBeNull();expect(readOidcSession()).toBeNull();
});

test("authorization code exchange retains the issued refresh token", async () => {
 await begin();
 server.use(http.post(`${issuer}/token`,async()=>HttpResponse.json({access_token:"access-token",id_token:await signed(),refresh_token:"issued-refresh",token_type:"Bearer",expires_in:300})));
 const session=await completeOidcLogin(callback());expect(session.refreshToken).toBe("issued-refresh");
 saveOidcSession(session);expect(readOidcSession()?.refreshToken).toBe("issued-refresh");
});

test("a stale 401 after account switch cannot clear or replay using the new session", async () => {
 await begin();const session=await completeOidcLogin(callback());saveOidcSession({...session,refreshToken:"old-refresh"});
 let release!:()=>void;let started!:()=>void;const ready=new Promise<void>(resolve=>{started=resolve});const gate=new Promise<void>(resolve=>{release=resolve});let callsToMe=0;
 server.use(http.get("/api/v1/me",async()=>{callsToMe++;started();await gate;return HttpResponse.json({code:"TOKEN_EXPIRED"},{status:401});}));
 const request=api.GET("/me");await ready;clearOidcSession();saveOidcSession({...session,idToken:"new-identity",accessToken:"new-account",refreshToken:"new-refresh"});release();
 expect((await request).response.status).toBe(401);expect(callsToMe).toBe(1);expect(readOidcSession()?.accessToken).toBe("new-account");
});
