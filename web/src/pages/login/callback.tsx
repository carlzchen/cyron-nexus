import { useEffect, useRef, useState } from "react";
import { Alert, Button, Card, Space, Spin, theme } from "antd";
import { useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { auth } from "@/api/client";
import { useI18n } from "@/i18n";
import { completeOidcLogin, isOidcMode, type OidcSession } from "@/api/oidc";

export default function LoginCallbackPage() {
  const location = useLocation();
  const navigate = useNavigate();
  const client = useQueryClient();
  const { t } = useI18n();
  const { token } = theme.useToken();
  const flight = useRef<Promise<OidcSession> | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let active = true;
    if (!flight.current) {
      const search = location.search;
      // Remove the authorization code immediately, including on unsuccessful callbacks.
      window.history.replaceState(null, "", "/login/callback");
      flight.current = (async () => {
        if (!isOidcMode()) throw new Error(t("login.not_enabled"));
        const session = await completeOidcLogin(search);
        // The gateway remains authoritative for token signature and organisation membership.
        const response = await fetch("/api/v1/me", { headers: { Authorization: `Bearer ${session.accessToken}` }, redirect: "error", cache: "no-store", signal: AbortSignal.timeout(15_000) });
        if (!response.ok) throw new Error(t("login.callback_denied"));
        return session;
      })();
    }
    void flight.current.then(session => {
      if (!active) return;
      client.clear(); auth.setOidc(session); navigate("/projects", { replace: true });
    }).catch(() => {
      if (!active) return;
      auth.clear(); setError(t("login.callback_error"));
    });
    return () => { active = false; };
    // `t` is only used to build an error message; re-running the callback on a language change
    // would replay the code exchange, so it is intentionally not a dependency.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.search, navigate, client]);
  return <div style={{ minHeight: "100vh", display: "grid", placeItems: "center", background: token.colorBgLayout }}>
    <Card title={t("login.title")} style={{ width: 480 }}>
      {error ? <Space direction="vertical" style={{ width: "100%" }}>
        <Alert type="error" showIcon message={error} role="alert" />
        <Button onClick={() => navigate("/login", { replace: true })}>{t("login.back")}</Button>
      </Space> : <Spin tip={t("login.progress")}><div style={{ height: 80 }} /></Spin>}
    </Card>
  </div>;
}
