import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { I18nProvider, LanguageSwitcher, translate, useI18n } from "./index";
import { MESSAGES } from "./messages";

function Probe() {
  const { t, locale } = useI18n();
  return (
    <div>
      <span data-testid="probe-flag">{t("nav.flags")}</span>
      <span data-testid="probe-locale">{locale}</span>
      <span data-testid="probe-vars">{t("flags.hit_group", { count: 3 })}</span>
    </div>
  );
}

function renderProbe() {
  return render(
    <I18nProvider>
      <Probe />
      <LanguageSwitcher />
    </I18nProvider>,
  );
}

describe("i18n", () => {
  afterEach(() => localStorage.clear());

  it("defaults to simplified Chinese", () => {
    renderProbe();
    expect(screen.getByTestId("probe-locale")).toHaveTextContent("zh-CN");
    expect(screen.getByTestId("probe-flag")).toHaveTextContent("核查提示");
    expect(screen.getByTestId("probe-vars")).toHaveTextContent("规则命中（3）");
  });

  it("switches to English and persists the choice", async () => {
    const user = userEvent.setup();
    renderProbe();

    await user.click(screen.getByRole("combobox"));
    await user.click(await screen.findByText("English"));

    await waitFor(() => expect(screen.getByTestId("probe-flag")).toHaveTextContent("Review alerts"));
    expect(screen.getByTestId("probe-locale")).toHaveTextContent("en");
    expect(screen.getByTestId("probe-vars")).toHaveTextContent("Rule hits (3)");
    expect(localStorage.getItem("nexus.locale")).toBe("en");
    expect(document.documentElement.lang).toBe("en");
  });

  it("switches to traditional Chinese", async () => {
    const user = userEvent.setup();
    renderProbe();

    await user.click(screen.getByRole("combobox"));
    await user.click(await screen.findByText("繁體中文"));

    await waitFor(() => expect(screen.getByTestId("probe-flag")).toHaveTextContent("核查提示"));
    expect(screen.getByTestId("probe-locale")).toHaveTextContent("zh-TW");
  });

  it("restores the stored locale on the next mount", () => {
    localStorage.setItem("nexus.locale", "en");
    renderProbe();
    expect(screen.getByTestId("probe-flag")).toHaveTextContent("Review alerts");
  });

  it("keeps every translation complete and placeholder-compatible", () => {
    const placeholders = (text: string) => [...text.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();
    const source = MESSAGES["zh-CN"] as Record<string, string>;
    for (const locale of ["zh-TW", "en"] as const) {
      const dict = MESSAGES[locale] as Record<string, string>;
      for (const [key, value] of Object.entries(source)) {
        expect(dict[key], `${key} is missing in ${locale}`).toBeTruthy();
        expect(placeholders(dict[key]), `${key} has different placeholders in ${locale}`).toEqual(
          placeholders(value),
        );
      }
    }
  });

  it("falls back to the source language and then to the key", () => {
    expect(translate("en", "nav.flags")).toBe("Review alerts");
    expect(translate("en", "missing.key")).toBe("missing.key");
    expect(translate("en", "flags.hit_group", { count: 2 })).toBe("Rule hits (2)");
  });
});
