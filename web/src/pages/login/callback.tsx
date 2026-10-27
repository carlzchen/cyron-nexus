import { useEffect, useRef, useState } from "react";
import { Alert, Button, Card, Space, Spin } from "antd";
import { useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { auth } from "@/api/client";
import { completeOidcLogin, isOidcMode, type OidcSession } from "@/api/oidc";

export default function LoginCallbackPage() {
  const location = useLocation();
  const navigate = useNavigate();
  const client = useQueryClient();
  const flight = useRef<Promise<OidcSession> | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let active = true;
    if (!flight.current) {
      const search = location.search;
      // Remove the authorization code immediately, including on unsuccessful callbacks.
      window.history.replaceState(null, "", "/login/callback");
      flight.current = (async () => {
        if (!isOidcMode()) throw new Error("当前未启用企业登录。");
        const session = await completeOidcLogin(search);
        // The gateway remains authoritative for token signature and organisation membership.
        const response = await fetch("/api/v1/me", { headers: { Authorization: `Bearer ${session.accessToken}` }, redirect: "error", cache: "no-store", signal: AbortSignal.timeout(15_000) });
        if (!response.ok) throw new Error("登录未获授权，请确认账号所属机构已配置。");
        return session;
      })();
    }
    void flight.current.then(session => {
      if (!active) return;
      client.clear(); auth.setOidc(session); navigate("/projects", { replace: true });
    }).catch(() => {
      if (!active) return;
      auth.clear(); setError("登录未完成或未获授权，请返回登录页重试。");
    });
    return () => { active = false; };
  }, [location.search, navigate, client]);
  return <div style={{ minHeight: "100vh", display: "grid", placeItems: "center", background: "#f0f2f5" }}>
    <Card title="Cyron Nexus 登录" style={{ width: 480 }}>
      {error ? <Space direction="vertical" style={{ width: "100%" }}>
        <Alert type="error" showIcon message={error} role="alert" />
        <Button onClick={() => navigate("/login", { replace: true })}>返回登录页</Button>
      </Space> : <Spin tip="正在完成登录…"><div style={{ height: 80 }} /></Spin>}
    </Card>
  </div>;
}
