/** Minimal chrome for the one-step flow: wordmark, a way into the full workbench, sign-out. */
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { auth } from "@/api/client";
import { isOidcMode, readOidcSession, submitOidcLogout } from "@/api/oidc";
import { useMe } from "@/api/hooks";
import "./brief.css";

export function Shell({ children }: { children: ReactNode }) {
  const me = useMe();
  const logout = () => {
    const session = isOidcMode() ? readOidcSession() : null;
    auth.clear();
    if (session) submitOidcLogout(session);
    else window.location.assign("/login");
  };
  return (
    <div className="bf">
      <header className="bf-top">
        <Link to="/" className="bf-mark">CYRON <b>NEXUS</b></Link>
        <nav>
          <Link to="/projects">工作台</Link>
          <span className="bf-user">{me.data?.display_name} · {me.data?.org.name}</span>
          <button type="button" onClick={logout}>退出</button>
        </nav>
      </header>
      <main>{children}</main>
    </div>
  );
}
