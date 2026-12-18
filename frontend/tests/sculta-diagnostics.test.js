import { describe, expect, it } from "vitest";

import report from "../generated/sculta-diagnostics.json";
import {
  buildScultaDiagnosticRows,
  countBySeverity,
  formatSectionSummary,
  formatWallMM,
  formatWallSummary,
  summarizeScultaDiagnostics
} from "../lib/sculta-diagnostics";
import {
  MIN_PRINTABLE_WALL_MM,
  classifyClearance,
  classifyLint,
  classifyPartDiagnostics,
  parseClearanceOutput,
  parseSectionOutput
} from "../../tools/sculta/diagnose-lib.mjs";

const SCRIPT_IDS = [
  "scripts/a1-mini-sculta.pipe",
  "scripts/a1-sculta.pipe",
  "scripts/ams-lite-sculta.pipe",
  "scripts/p1s-sculta.pipe",
  "scripts/x1c-sculta.pipe",
  "scripts/parts/first-layer.pipe",
  "scripts/parts/flow-test.pipe",
  "scripts/parts/nozzle-dock.pipe",
  "scripts/parts/pa-tower.pipe",
  "scripts/parts/spool-holder.pipe",
  "scripts/parts/temp-tower-5.pipe",
  "scripts/parts/temp-tower-8.pipe",
  "scripts/parts/vfa-block.pipe"
];

describe("T5-4 Sculta 查询结果解析", () => {
  it("解析 CLEAR 与 CONTACT 两类 clearance 输出", () => {
    const parsed = parseClearanceOutput(
      [
        "query: clearance(a, c): CLEAR min_dist=5.0000 closest_a=[10,10,5]",
        "query: clearance(a, b): CONTACT (min_dist=0.0000, aabb_gap=[-10,0,0])"
      ].join("\n")
    );
    expect(parsed).toEqual([
      { a: "a", b: "c", kind: "CLEAR", min_distance: 5 },
      { a: "a", b: "b", kind: "CONTACT", min_distance: 0 }
    ]);
  });

  it("解析 section 输出中的回环、面积、周长、XY 与尺寸", () => {
    const parsed = parseSectionOutput(
      "query: section(toolhead, z=235.000): loops=1 area=3712.0000 perim=244.0000 xy=[-52.000,-85.000]..[12.000,-27.000] size=[64.000,58.000]"
    );
    expect(parsed).toEqual([
      {
        part: "toolhead",
        z: 235,
        loops: 1,
        area: 3712,
        perimeter: 244,
        xy_min: [-52, -85],
        xy_max: [12, -27],
        size: [64, 58]
      }
    ]);
  });

  it("无查询行/异常输入返回空数组，不抛错", () => {
    expect(parseClearanceOutput("OK parts=2")).toEqual([]);
    expect(parseSectionOutput(null)).toEqual([]);
    expect(parseClearanceOutput(undefined)).toEqual([]);
  });
});

describe("T5-4 诊断规则", () => {
  const goodInv = {
    watertight: true,
    non_manifold_edges: 0,
    boundary_edges: 0,
    degenerate_faces: 0,
    nan_verts: 0
  };

  it("水密且壁厚正常的可打印件无诊断", () => {
    expect(
      classifyPartDiagnostics({
        kind: "printable",
        partName: "part",
        invariants: goodInv,
        features: { wall_thickness: { min: 0.45, median: 0.45, samples: 10 } },
        sections: [{ loops: 1, area: 10 }]
      })
    ).toEqual([]);
  });

  it("水密/拓扑异常全部识别为错误", () => {
    const diagnostics = classifyPartDiagnostics({
      kind: "twin",
      partName: "bad",
      invariants: {
        watertight: false,
        non_manifold_edges: 2,
        boundary_edges: 1,
        degenerate_faces: 3,
        nan_verts: 1
      },
      features: {},
      sections: []
    });
    expect(diagnostics.map((item) => item.code)).toEqual([
      "NOT_WATERTIGHT",
      "NON_MANIFOLD_EDGES",
      "BOUNDARY_EDGES",
      "DEGENERATE_FACES",
      "NAN_VERTICES"
    ]);
    expect(diagnostics.every((item) => item.severity === "error")).toBe(true);
  });

  it("可打印件薄于阈值时警告，未采样时提示", () => {
    const thin = classifyPartDiagnostics({
      kind: "printable",
      partName: "thin",
      invariants: goodInv,
      features: { wall_thickness: { min: MIN_PRINTABLE_WALL_MM - 0.01, median: 0.4 } },
      sections: [{ loops: 1 }]
    });
    expect(thin[0]).toMatchObject({ severity: "warn", code: "THIN_WALL", part: "thin" });

    const missing = classifyPartDiagnostics({
      kind: "printable",
      partName: "unknown",
      invariants: goodInv,
      features: { wall_thickness: null },
      sections: [{ loops: 1 }]
    });
    expect(missing[0]).toMatchObject({ severity: "info", code: "WALL_THICKNESS_UNAVAILABLE" });
  });

  it("所有截面为空时提示，工程模型不做可打印壁厚告警", () => {
    const empty = classifyPartDiagnostics({
      kind: "printable",
      partName: "empty",
      invariants: goodInv,
      features: { wall_thickness: { min: 1, median: 1 } },
      sections: [{ loops: 0 }, { loops: 0 }]
    });
    expect(empty[0].code).toBe("EMPTY_SECTIONS");

    const twin = classifyPartDiagnostics({
      kind: "twin",
      partName: "assembly",
      invariants: goodInv,
      features: { wall_thickness: { min: 0.1, median: 0.1 } },
      sections: [{ loops: 1 }]
    });
    expect(twin).toEqual([]);
  });

  it("lint findings 与 clearance 相交错误可归并，FlushContact 消歧", () => {
    expect(
      classifyLint({
        clean: false,
        findings: [{ severity: "warn", code: "GRAZING_GAP", part: "body", message: "near" }]
      })[0]
    ).toMatchObject({ severity: "warn", code: "LINT_GRAZING_GAP", part: "body" });

    const intersecting = [{ a: "body", b: "gantry", kind: "INTERSECTING", min_distance: 0 }];
    expect(classifyClearance(intersecting, []).map((item) => item.code)).toEqual([
      "ASSEMBLY_INTERSECTING"
    ]);
    expect(
      classifyClearance(intersecting, [{ a: "gantry", b: "body", kind: "FlushContact" }])
    ).toEqual([]);
  });
});

describe("T5-4 提交的诊断报告", () => {
  it("报告元数据明确工具版本、许可、能力与非目标", () => {
    expect(report.schema_version).toBe(1);
    expect(report.tool).toMatchObject({
      name: "sculta-3d",
      version: "0.4.7",
      license: "GPL-3.0-or-later",
      runtime_dependency: false
    });
    expect(report.capabilities.used).toEqual([
      "inspect",
      "lint",
      "features",
      "clearance",
      "section"
    ]);
    expect(report.capabilities.boundaries.join("\n")).toContain("不执行切片");
    expect(report.capabilities.boundaries.join("\n")).toContain("不分析用户上传");
  });

  it("覆盖全部内置 .pipe 脚本与零件，全部水密且零错误", () => {
    expect(report.scripts.map((script) => script.id).sort()).toEqual([...SCRIPT_IDS].sort());
    expect(report.summary.scripts).toBe(13);
    expect(report.summary.parts).toBeGreaterThanOrEqual(30);
    expect(report.summary.watertight_parts).toBe(report.summary.parts);
    expect(report.summary.diagnostics).toEqual({ error: 0, warn: 0, info: 0 });
    for (const script of report.scripts) {
      expect(script.ok).toBe(true);
      expect(script.lint.clean).toBe(true);
      for (const part of script.parts) {
        expect(part.invariants.watertight, `${script.id}/${part.name}`).toBe(true);
        expect(part.invariants.non_manifold_edges).toBe(0);
        expect(part.invariants.degenerate_faces).toBe(0);
        expect(part.sections.length).toBeGreaterThan(0);
        expect(part.sections.some((section) => section.loops > 0)).toBe(true);
      }
    }
  });

  it("实际使用 features 与 clearance：可打印最小壁厚 0.45mm，装配有接触图", () => {
    expect(report.summary.printable_min_wall_mm).toBeCloseTo(0.45, 2);
    const flow = report.scripts.find((script) => script.id === "scripts/parts/flow-test.pipe");
    expect(flow.parts[0].features.wall_thickness.min).toBeCloseTo(0.45, 2);
    expect(flow.parts[0].sections[0].loops).toBeGreaterThan(0);

    const mini = report.scripts.find((script) => script.id === "scripts/a1-mini-sculta.pipe");
    expect(mini.clearance.length).toBe(10);
    expect(mini.lint.contacts.length).toBeGreaterThanOrEqual(4);
    expect(mini.lint.contacts.every((item) => item.kind === "FlushContact")).toBe(true);
  });
});

describe("T5-4 诊断页面视图纯函数", () => {
  it("汇总与报告 summary 一致", () => {
    const summary = summarizeScultaDiagnostics(report);
    expect(summary.scripts).toBe(report.summary.scripts);
    expect(summary.parts).toBe(report.summary.parts);
    expect(summary.watertightParts).toBe(report.summary.watertight_parts);
    expect(summary.minPrintableWallMM).toBeCloseTo(0.45, 2);
    expect(summary.diagnostics).toEqual({ error: 0, warn: 0, info: 0 });
  });

  it("行构建区分 8 个可打印件与 5 个工程资产", () => {
    const rows = buildScultaDiagnosticRows(report);
    expect(rows).toHaveLength(13);
    expect(rows.filter((row) => row.kind === "printable")).toHaveLength(8);
    expect(rows.filter((row) => row.kind === "twin")).toHaveLength(5);
    expect(rows.every((row) => row.ok && row.watertight)).toBe(true);
  });

  it("壁厚/截面格式化与缺失值防御", () => {
    expect(formatWallMM(0.45)).toBe("0.45 mm");
    expect(formatWallMM(null)).toBe("未采样");
    expect(
      formatWallSummary({ features: { wall_thickness: { min: 0.45, median: 0.5 } } })
    ).toBe("最薄 0.45 mm · 中位 0.50 mm");
    expect(formatWallSummary({})).toBe("壁厚未采样");
    expect(
      formatSectionSummary({
        sections: [
          { loops: 1, area: 100 },
          { loops: 2, area: 120 }
        ]
      })
    ).toBe("2 截面 · 回环 1–2 · 面积 100.00–120.00 mm²");
    expect(formatSectionSummary({})).toBe("无截面数据");
  });

  it("缺失/畸形报告不会让汇总抛错", () => {
    expect(summarizeScultaDiagnostics(null)).toEqual({
      scripts: 0,
      parts: 0,
      printableScripts: 0,
      watertightParts: 0,
      minPrintableWallMM: null,
      diagnostics: { error: 0, warn: 0, info: 0 }
    });
    expect(buildScultaDiagnosticRows({ scripts: "bad" })).toEqual([]);
    expect(countBySeverity([{ severity: "warn" }, { severity: "nope" }])).toEqual({
      error: 0,
      warn: 1,
      info: 0
    });
  });
});
