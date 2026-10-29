import { act, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { DARK_QUERY, systemPrefersDark, useSystemDark } from "./theme";

function Probe() {
  return <span data-testid="dark">{String(useSystemDark())}</span>;
}

describe("theme", () => {
  const original = window.matchMedia;

  afterEach(() => {
    Object.defineProperty(window, "matchMedia", { configurable: true, writable: true, value: original });
  });

  it("defaults to light when matchMedia is unavailable", () => {
    Object.defineProperty(window, "matchMedia", { configurable: true, writable: true, value: undefined });
    expect(systemPrefersDark()).toBe(false);
  });

  it("follows the OS preference and reacts to changes while open", () => {
    let listener: ((event: MediaQueryListEvent) => void) | null = null;
    const media = {
      matches: true,
      media: DARK_QUERY,
      onchange: null,
      addEventListener: (_type: string, callback: (event: MediaQueryListEvent) => void) => {
        listener = callback;
      },
      removeEventListener: () => undefined,
      addListener: () => undefined,
      removeListener: () => undefined,
      dispatchEvent: () => false,
    };
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      writable: true,
      value: () => media,
    });

    expect(systemPrefersDark()).toBe(true);
    render(<Probe />);
    expect(screen.getByTestId("dark")).toHaveTextContent("true");

    act(() => listener?.({ matches: false } as MediaQueryListEvent));
    expect(screen.getByTestId("dark")).toHaveTextContent("false");
  });
});
