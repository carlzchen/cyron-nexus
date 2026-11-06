import { describe, expect, it } from "vitest";
import { focusElements } from "./focus";

const n = (id: string, name: string, is_issuer = false) => ({ id, name, kind: "company", is_issuer, is_private: false, uscc: null }) as never;
const e = (src: string, dst: string, rel_type: string, k = `${src}${dst}${rel_type}`) => ({ edge_key: k, src, dst, rel_type, strength: "strong", provider: "document" }) as never;

describe("focusElements", () => {
  const holders = Array.from({ length: 9 }, (_, i) => n(`h${i}`, `股东${i}`));
  const sub = {
    backend: "neo4j", truncated: false,
    nodes: [n("i", "甲公司首次公开发行股票", true), n("i2", "甲公司"), n("c", "乙公司"), n("x", "丙公司"), ...holders],
    edges: [e("c", "i", "CUSTOMER_OF"), e("c", "i2", "SUPPLIER_OF"), ...holders.map((h) => e((h as { id: string }).id, "i", "HOLDS")), e("x", "c", "HOLDS"), e("x", "h0", "HOLDS")],
  } as never;

  it("merges issuer aliases, flags both-side parties and collapses big groups", () => {
    const v = focusElements(sub, new Set(), false);
    const ids = v.elements.filter((x) => x.group === "nodes").map((x) => x.data.id);
    expect(ids).not.toContain("i2");
    expect(v.alerts).toBe(1);
    expect(v.groups.find((g) => g.role === "股东")).toMatchObject({ size: 9, collapsed: true });
    expect(ids).toContain("cluster:股东");
    expect(ids).toContain("x"); // bridges the alert party and the shareholder cluster
  });

  it("expands a group on request", () => {
    const v = focusElements(sub, new Set(["股东"]), false);
    expect(v.elements.some((x) => x.data.id === "h3")).toBe(true);
  });
});
