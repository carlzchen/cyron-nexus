import { useState, type FormEvent } from "react";
import { Alert, Button, Card, Input, Space, Typography, theme } from "antd";
import { useNavigate } from "react-router-dom";
import { isOidcMode, prepareOidcLogin } from "@/api/oidc";
import { auth } from "@/api/client";
import { LanguageSwitcher, useI18n } from "@/i18n";

/**
 * Enterprise login uses Keycloak. Manual token entry is only available in explicit dev mode.
 */
export default function LoginPage() {
  const [token, setToken] = useState("");
  const [error, setError] = useState<string | null>(null);
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const enterprise = isOidcMode();
  const { t } = useI18n();
  const { token: themeToken } = theme.useToken();
  const login = async () => {
    setBusy(true); setError(null); auth.clear();
    try { location.assign(await prepareOidcLogin()); }
    catch (e) { setError(e instanceof Error ? e.message : t("login.unavailable")); setBusy(false); }
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const value = token.trim();
    if (value.length === 0) {
      setError(t("login.token_required"));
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
        background: themeToken.colorBgLayout,
      }}
    >
      <Card title={t("login.title")} style={{ width: 480 }} extra={<LanguageSwitcher />}>
        {enterprise ? (
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            <Typography.Paragraph type="secondary">{t("login.oidc_hint")}</Typography.Paragraph>
            {error ? <Alert type="error" showIcon message={error} role="alert" /> : null}
            <Button type="primary" block loading={busy} onClick={() => void login()}>{t("login.oidc_button")}</Button>
          </Space>
        ) : <>
        <Typography.Paragraph type="secondary">
          {t("login.dev_hint")}
        </Typography.Paragraph>
        <form onSubmit={submit}>
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            <Input.TextArea
              data-testid="login-token"
              aria-label={t("login.token_aria")}
              placeholder={t("login.token_placeholder")}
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
              {t("login.submit")}
            </Button>
          </Space>
        </form>
        </>}
      </Card>
    </div>
  );
}
