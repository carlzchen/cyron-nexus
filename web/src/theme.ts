import { useEffect, useState } from "react";
import { theme as antdTheme, type ThemeConfig } from "antd";

export const DARK_QUERY = "(prefers-color-scheme: dark)";

/** System colour-scheme preference (SSR/test safe: no matchMedia means light). */
export function systemPrefersDark(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  return window.matchMedia(DARK_QUERY).matches;
}

/**
 * Follow the OS light/dark preference and react to changes while the page is open.
 *
 * The product does not keep a per-user override yet: the login page and the app shell should look
 * native on both a phone and a desktop, so the system setting is the source of truth.
 */
export function useSystemDark(): boolean {
  const [dark, setDark] = useState(systemPrefersDark);

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const media = window.matchMedia(DARK_QUERY);
    const onChange = (event: MediaQueryListEvent) => setDark(event.matches);
    // Safari < 14 only has addListener/removeListener.
    if (typeof media.addEventListener === "function") {
      media.addEventListener("change", onChange);
      return () => media.removeEventListener("change", onChange);
    }
    media.addListener?.(onChange);
    return () => media.removeListener?.(onChange);
  }, []);

  return dark;
}


/**
 * The visual language: a private-bank palette (deep navy, warm ivory, muted gold) instead of
 * antd's stock blue. Light mode reads like a printed working paper; dark mode keeps the same
 * hierarchy with a near-black surface and a soft gold accent.
 */
export const NAVY = "#0B2545";
export const GOLD = "#B08D57";

const SERIF = 'Georgia, "Times New Roman", "Songti SC", "Noto Serif CJK SC", serif';
const SANS =
  '-apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif';

export function buildTheme(dark: boolean): ThemeConfig {
  const gold = dark ? "#D3B784" : GOLD;
  return {
    algorithm: dark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
    token: {
      colorPrimary: dark ? gold : NAVY,
      colorInfo: dark ? gold : NAVY,
      colorLink: dark ? gold : "#8A6A32",
      colorLinkHover: dark ? "#E4CD9E" : NAVY,
      colorBgLayout: dark ? "#090D12" : "#F6F4EF",
      colorBgContainer: dark ? "#111720" : "#FFFFFF",
      colorBorder: dark ? "#2A3442" : "#E3DED3",
      colorBorderSecondary: dark ? "#212A36" : "#ECE7DD",
      colorText: dark ? "#E9E4D8" : "#1F2430",
      colorTextSecondary: dark ? "#9AA6B2" : "#6B6F76",
      borderRadius: 4,
      fontFamily: SANS,
      fontSize: 14,
      controlHeight: 36,
    },
    components: {
      Layout: {
        headerBg: dark ? "#090D12" : NAVY,
        headerHeight: 68,
        headerPadding: "0 32px",
        siderBg: dark ? "#0E141B" : "#FFFFFF",
        bodyBg: dark ? "#090D12" : "#F6F4EF",
        footerBg: dark ? "#090D12" : "#F6F4EF",
      },
      Menu: {
        itemHeight: 38,
        itemMarginInline: 8,
        itemBorderRadius: 4,
        itemSelectedBg: dark ? "rgba(211,183,132,0.16)" : "rgba(11,37,69,0.06)",
        itemSelectedColor: dark ? "#E9D6AE" : NAVY,
        itemHoverBg: dark ? "rgba(255,255,255,0.05)" : "rgba(11,37,69,0.035)",
        groupTitleColor: dark ? "#7C8794" : "#96999E",
        groupTitleFontSize: 11,
      },
      Card: { paddingLG: 22, headerFontSize: 15, headerHeight: 48 },
      Button: { fontWeight: 500, primaryShadow: "none", defaultShadow: "none" },
      Table: {
        headerBg: "transparent",
        headerColor: dark ? "#A6B0BC" : "#70747B",
        headerSplitColor: "transparent",
        rowHoverBg: dark ? "rgba(255,255,255,0.03)" : "rgba(11,37,69,0.025)",
      },
      Typography: { titleMarginBottom: 8, titleMarginTop: 0 },
      Input: { paddingBlock: 6 },
      Tag: { borderRadiusSM: 2 },
    },
  };
}

export const SERIF_STACK = SERIF;
