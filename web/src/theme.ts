import { useEffect, useState } from "react";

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
