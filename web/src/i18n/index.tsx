import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";
import { Select } from "antd";
import enUS from "antd/locale/en_US";
import zhCN from "antd/locale/zh_CN";
import zhTW from "antd/locale/zh_TW";
import { LOCALES, MESSAGES, type Locale, type MessageKey } from "./messages";

export type { Locale } from "./messages";

const STORAGE_KEY = "nexus.locale";

type Vars = Record<string, string | number>;

// Non-React modules (API clients, error builders) still need the active language. The provider
// keeps this in sync; before the provider mounts it mirrors the persisted choice.
let activeLocale: Locale | null = null;

function currentLocaleValue(): Locale {
  if (activeLocale !== null) return activeLocale;
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    if (isLocale(stored)) return stored;
  } catch {
    // Storage unavailable: fall through to the default.
  }
  return "zh-CN";
}

/** Translate a message from non-React code using the currently selected language. */
export function translateCurrent(key: MessageKey | string, vars?: Vars): string {
  return translate(currentLocaleValue(), key, vars);
}

export function translate(locale: Locale, key: MessageKey | string, vars?: Vars): string {
  const dict = MESSAGES[locale] as Record<string, string>;
  const fallback = MESSAGES["zh-CN"] as Record<string, string>;
  let text = dict[key] ?? fallback[key] ?? key;
  if (vars) {
    for (const [name, value] of Object.entries(vars)) {
      text = text.replaceAll(`{${name}}`, String(value));
    }
  }
  return text;
}

export function isLocale(value: unknown): value is Locale {
  return typeof value === "string" && value in MESSAGES;
}

/** Whether the source dictionary defines this key (used for dynamic keys like status.<code>). */
export function hasMessage(key: string): boolean {
  return key in MESSAGES["zh-CN"];
}

function storedLocale(): Locale {
  try {
    const value = localStorage.getItem(STORAGE_KEY);
    if (isLocale(value)) return value;
  } catch {
    // Storage can be unavailable (private mode / tests); fall through to the default.
  }
  return "zh-CN";
}

type I18nValue = {
  locale: Locale;
  setLocale: (locale: Locale) => void;
  t: (key: MessageKey | string, vars?: Vars) => string;
};

// A default value keeps `useI18n()` usable in tests and in isolated component renders: those see
// the source language (zh-CN), which is exactly what the existing assertions expect.
const I18nContext = createContext<I18nValue>({
  locale: "zh-CN",
  setLocale: () => undefined,
  t: (key, vars) => translate("zh-CN", key, vars),
});

export function I18nProvider({ children }: { children: ReactNode }) {
  const [locale, setLocaleState] = useState<Locale>(storedLocale);

  const setLocale = useCallback((next: Locale) => {
    activeLocale = next;
    setLocaleState(next);
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch {
      // Persisting is best-effort; the in-memory choice still applies.
    }
  }, []);

  useEffect(() => {
    activeLocale = locale;
    document.documentElement.lang = locale;
  }, [locale]);

  const value = useMemo<I18nValue>(
    () => ({ locale, setLocale, t: (key, vars) => translate(locale, key, vars) }),
    [locale, setLocale],
  );

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nValue {
  return useContext(I18nContext);
}

/** antd's own component copy (pagination, empty state, …) follows the same locale. */
export function antdLocale(locale: Locale) {
  if (locale === "zh-TW") return zhTW;
  if (locale === "en") return enUS;
  return zhCN;
}

/** Three display languages, each labelled in its own script. */
export function LanguageSwitcher({ color }: { color?: string }) {
  const { locale, setLocale, t } = useI18n();
  return (
    <Select
      size="small"
      aria-label={t("shell.language")}
      value={locale}
      onChange={setLocale}
      options={LOCALES}
      popupMatchSelectWidth={false}
      style={{ width: 116, ...(color ? { color } : {}) }}
      data-testid="language-switcher"
    />
  );
}
