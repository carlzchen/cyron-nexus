import { useState, type FormEvent } from "react";
import { Alert, Button, Card, Input, Space, Typography } from "antd";
import { useNavigate } from "react-router-dom";
import { isOidcMode, prepareOidcLogin } from "@/api/oidc";
import { auth } from "@/api/client";

/**
 * Enterprise login uses Keycloak. Manual token entry is only available in explicit dev mode.
 */
export default function LoginPage() {
  const [token, setToken] = useState("");
  const [error, setError] = useState<string | null>(null);
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const enterprise = isOidcMode();
  const login = async () => {
    setBusy(true); setError(null); auth.clear();
    try { location.assign(await prepareOidcLogin()); }
    catch (e) { setError(e instanceof Error ? e.message : "登录服务暂不可用"); setBusy(false); }
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const value = token.trim();
    if (value.length === 0) {
      setError("请粘贴访问令牌");
      return;
    }
    setError(null);
    auth.set(value);
    navigate("/projects", { replace: true });
  };

  return (
    <div
      data-testid="page-login"
      style={{
        minHeight: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        background: "#f0f2f5",
      }}
    >
      <Card title="Cyron Nexus 登录" style={{ width: 480 }}>
        {enterprise ? (
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            <Typography.Paragraph type="secondary">使用企业账号登录 Cyron Nexus。</Typography.Paragraph>
            {error ? <Alert type="error" showIcon message={error} role="alert" /> : null}
            <Button type="primary" block loading={busy} onClick={() => void login()}>企业账号登录</Button>
          </Space>
        ) : <>
        <Typography.Paragraph type="secondary">
          开发模式：粘贴 <code>make dev-token</code> 生成的访问令牌。
        </Typography.Paragraph>
        <form onSubmit={submit}>
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            <Input.TextArea
              data-testid="login-token"
              aria-label="访问令牌"
              placeholder="粘贴 Bearer token"
              autoSize={{ minRows: 3, maxRows: 6 }}
              value={token}
              onChange={(event) => setToken(event.target.value)}
            />
            {error ? (
              <Typography.Text type="danger" data-testid="login-error">
                {error}
              </Typography.Text>
            ) : null}
            <Button type="primary" htmlType="submit" block data-testid="login-submit">
              登录
            </Button>
          </Space>
        </form>
        </>}
      </Card>
    </div>
  );
}
