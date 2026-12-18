import { describe, expect, it } from "vitest";

import {
  riskSummaryLine,
  severityLabel,
  severityVariant,
  summarizeRiskChecks,
  worstSeverity
} from "../components/production/artifact-risk-card";

/**
 * T4-4 产物风险卡片：只测纯函数（severity 映射 / 汇总聚合 / 摘要文案），
 * 不渲染 React 组件（vitest 为 node 环境，无 jsdom）。
 */

const SAMPLE_PAYLOAD = {
  file_name: "sample.3mf",
  note: "以下提示由启发式规则生成，仅供参考。",
  plate_count: 2,
  plates: [
    {
      plate_index: 1,
      plate_name: "盘一",
      checks: [
        { code: "bed_contact", severity: "ok", title: "贴床面积", message: "正常", detail: {} },
        { code: "thin_wall", severity: "info", title: "薄壁检查", message: "未命中", detail: {} }
      ]
    },
    {
      plate_index: 2,
      plate_name: "盘二",
      checks: [
        { code: "build_volume", severity: "warning", title: "越界", message: "超出", detail: {} },
        { code: "tall_narrow", severity: "ok", title: "高窄比", message: "未命中", detail: {} }
      ]
    }
  ]
};

describe("severityLabel / severityVariant", () => {
  it("四档 severity 映射中文与分色", () => {
    expect(severityLabel("ok")).toBe("正常");
    expect(severityLabel("info")).toBe("提示");
    expect(severityLabel("warning")).toBe("注意");
    expect(severityLabel("error")).toBe("异常");
    expect(severityVariant("ok")).toBe("success");
    expect(severityVariant("info")).toBe("info");
    expect(severityVariant("warning")).toBe("warning");
    expect(severityVariant("error")).toBe("destructive");
  });

  it("未知 / 缺失值原样兜底", () => {
    expect(severityLabel("future")).toBe("future");
    expect(severityLabel(undefined)).toBe("-");
    expect(severityVariant("future")).toBe("outline");
    expect(severityVariant(null)).toBe("outline");
  });
});

describe("worstSeverity", () => {
  it("取最差档位", () => {
    expect(worstSeverity([{ severity: "ok" }, { severity: "warning" }, { severity: "info" }])).toBe("warning");
    expect(worstSeverity([{ severity: "info" }, { severity: "error" }])).toBe("error");
    expect(worstSeverity([{ severity: "ok" }])).toBe("ok");
  });

  it("空 / 未知档位返回 null", () => {
    expect(worstSeverity([])).toBeNull();
    expect(worstSeverity(null)).toBeNull();
    expect(worstSeverity([{ severity: "unknown" }])).toBeNull();
  });
});

describe("summarizeRiskChecks", () => {
  it("按盘聚合计数并取全局最差档位", () => {
    const summary = summarizeRiskChecks(SAMPLE_PAYLOAD);
    expect(summary.fileName).toBe("sample.3mf");
    expect(summary.note).toContain("仅供参考");
    expect(summary.plateCount).toBe(2);
    expect(summary.summary).toEqual({ ok: 2, info: 1, warning: 1, error: 0 });
    expect(summary.worst).toBe("warning");
    expect(summary.plates[0].worst).toBe("info");
    expect(summary.plates[1].worst).toBe("warning");
    expect(summary.plates[1].checks[0].code).toBe("build_volume");
  });

  it("plates 缺失 / 结构异常时不抛异常", () => {
    const summary = summarizeRiskChecks(null);
    expect(summary.plates).toEqual([]);
    expect(summary.plateCount).toBe(0);
    expect(summary.worst).toBeNull();
    expect(summarizeRiskChecks({}).summary).toEqual({ ok: 0, info: 0, warning: 0, error: 0 });
    // check 缺 severity / detail 不是对象时也能兜底
    const loose = summarizeRiskChecks({ plates: [{ checks: [{ code: "x" }] }] });
    expect(loose.plates[0].checks[0].severity).toBe("ok");
    expect(loose.plates[0].checks[0].detail).toEqual({});
  });
});

describe("riskSummaryLine", () => {
  it("有注意 / 提示时列出计数", () => {
    const summary = summarizeRiskChecks(SAMPLE_PAYLOAD);
    expect(riskSummaryLine(summary)).toBe("启发式提示：1 项注意、1 项提示");
  });

  it("全 ok 显示未发现风险", () => {
    const summary = summarizeRiskChecks({
      plates: [{ checks: [{ severity: "ok", code: "a" }, { severity: "ok", code: "b" }] }]
    });
    expect(riskSummaryLine(summary)).toBe("启发式检查未发现风险");
  });

  it("空摘要返回空串", () => {
    expect(riskSummaryLine(null)).toBe("");
  });
});
