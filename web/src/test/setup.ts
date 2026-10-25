import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterAll, afterEach } from "vitest";
import { server } from "./msw/server";

// jsdom's storage is not exposed as the bare `localStorage` global in this
// environment (Node 22 ships an unavailable experimental implementation).
const storageData = new Map<string, string>();
const storage: Storage = {
  get length() {
    return storageData.size;
  },
  clear: () => storageData.clear(),
  getItem: (key) => (storageData.has(key) ? (storageData.get(key) ?? null) : null),
  key: (index) => Array.from(storageData.keys())[index] ?? null,
  removeItem: (key) => {
    storageData.delete(key);
  },
  setItem: (key, value) => {
    storageData.set(key, String(value));
  },
};
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: storage });

// antd needs matchMedia in jsdom
Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: (query: string) => ({
    matches: false, media: query, onchange: null,
    addListener: () => {}, removeListener: () => {}, addEventListener: () => {}, removeEventListener: () => {},
    dispatchEvent: () => false,
  }),
});

// Start MSW before test modules are imported: the typed API client captures
// `globalThis.fetch` when createClient() runs at import time.
server.listen({ onUnhandledRequest: "error" });

// Node's fetch requires an absolute URL; the API client is configured with the
// browser-style base path "/api/v1". Resolve it against the jsdom origin.
const NativeRequest = globalThis.Request;
class RelativeRequest extends NativeRequest {
  constructor(input: RequestInfo | URL, init?: RequestInit) {
    const resolved =
      typeof input === "string" && input.startsWith("/")
        ? new URL(input, window.location.origin).toString()
        : input instanceof URL
          ? input.toString()
          : input;
    super(resolved as RequestInfo, init);
  }
}
Object.defineProperty(globalThis, "Request", { configurable: true, writable: true, value: RelativeRequest });

const interceptedFetch = globalThis.fetch;
globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
  if (typeof input === "string" && input.startsWith("/")) {
    return interceptedFetch(new URL(input, window.location.origin).toString(), init);
  }
  return interceptedFetch(input, init);
}) as typeof fetch;


afterEach(() => {
  cleanup();
  server.resetHandlers();
  localStorage.clear();
  // Keep jsdom's location at the origin; the API middleware calls
  // location.assign("/login") on 401 and jsdom cannot navigate.
  window.history.replaceState({}, "", "/");
});

afterAll(() => server.close());
