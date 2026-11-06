import { describe, expect, it } from "vitest";
import { quickVerdict } from ".";

const report = (findings: { severity: string; title: string }[]) => ({ company: { short_name: "甲" }, findings, agents: [], seconds: 1 }) as never;

describe("quickVerdict", () => {
  it("leads with high risk and still mentions medium and info items", () => {
    const v = quickVerdict(report([{ severity: "high", title: "命中制裁" }, { severity: "medium", title: "高管持股" }, { severity: "info", title: "平台" }]));
    expect(v).toMatch(/^甲 存在 1 项高风险事项：命中制裁/);
    expect(v).toContain("1 项需关注事项（高管持股）");
    expect(v).toContain("1 项一般提示");
  });
  it("says clean when nothing is found", () => {
    expect(quickVerdict(report([]))).toBe("甲 未命中制裁名单，未发现高风险关联迹象。");
  });
});
