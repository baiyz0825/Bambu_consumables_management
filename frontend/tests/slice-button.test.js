import { describe, expect, it } from "vitest";

import {
  formatElapsed,
  formatPrintTime,
  formatWeight,
  sliceStatusHint,
  summarizeSliceResult
} from "../components/production/slice-button";

/**
 * T4-5d 产物切片按钮：只测纯函数（耗时 / 克重格式化、切片摘要聚合、
 * CLI 状态提示），不渲染 React 组件（vitest 为 node 环境，无 jsdom）。
 */

const SAMPLE_SLICE_PAYLOAD = {
  artifact_id: "a1",
  plate: 2,
  elapsed_s: 125.4,
  slicer_version: "BambuStudio-02.08.02.61",
  output: "demo-plate2.gcode.3mf",
  registered: true,
  plate_summary: {
    index: 2,
    prediction_s: 7391,
    total_time_s: 7391,
    weight_g: 48.92,
    layer_count: 312,
    filament_changes: 2,
    filaments: [
      { slot: 1, type: "PETG", color: "#F6DA5A", used_g: 48.92 },
      { slot: 2, type: "PLA", color: "#000000", used_g: 3.5 }
    ],
    warnings: [
      { msg: "bed_temperature_too_high_than_filament", level: "1", error_code: "1000C001" }
    ]
  }
};

describe("formatElapsed / formatPrintTime / formatWeight", () => {
  it("formatElapsed 紧凑格式化秒数", () => {
    expect(formatElapsed(125.4)).toBe("2 分 5 秒");
    expect(formatElapsed(59)).toBe("59 秒");
    expect(formatElapsed(0)).toBe("0 秒");
    expect(formatElapsed(null)).toBe("0 秒");
  });

  it("formatPrintTime 走「x小时y分」口径", () => {
    expect(formatPrintTime(7391)).toBe("2 小时 3 分");
    expect(formatPrintTime(600)).toBe("10 分");
    expect(formatPrintTime(undefined)).toBe("0 分");
  });

  it("formatWeight 保留 1 位小数，非法值为 —", () => {
    expect(formatWeight(48.92)).toBe("48.9 g");
    expect(formatWeight(0)).toBe("0.0 g");
    expect(formatWeight(undefined)).toBe("—");
    expect(formatWeight("abc")).toBe("—");
  });
});

describe("summarizeSliceResult", () => {
  it("聚合切片摘要字段", () => {
    const summary = summarizeSliceResult(SAMPLE_SLICE_PAYLOAD);
    expect(summary.plate).toBe(2);
    expect(summary.elapsedText).toBe("2 分 5 秒");
    expect(summary.printTimeText).toBe("2 小时 3 分");
    expect(summary.weightText).toBe("48.9 g");
    expect(summary.layerCount).toBe(312);
    expect(summary.filamentChanges).toBe(2);
    expect(summary.slicerVersion).toBe("BambuStudio-02.08.02.61");
    expect(summary.outputName).toBe("demo-plate2.gcode.3mf");
    expect(summary.registered).toBe(true);
    expect(summary.filaments).toHaveLength(2);
    expect(summary.filaments[0]).toEqual({ slot: 1, type: "PETG", color: "#F6DA5A", usedG: 48.92 });
    expect(summary.warnings).toEqual([
      { msg: "bed_temperature_too_high_than_filament", level: "1", errorCode: "1000C001" }
    ]);
  });

  it("缺失字段不臆造（null / 空列表）", () => {
    const summary = summarizeSliceResult({});
    expect(summary.plate).toBe(0);
    expect(summary.layerCount).toBeNull();
    expect(summary.filamentChanges).toBeNull();
    expect(summary.weightText).toBe("—");
    expect(summary.filaments).toEqual([]);
    expect(summary.warnings).toEqual([]);
  });

  it("total_time_s 缺失时回退 prediction_s", () => {
    const summary = summarizeSliceResult({
      plate_summary: { prediction_s: 600 },
      elapsed_s: 3
    });
    expect(summary.printTimeText).toBe("10 分");
  });

  it("完全空输入不抛异常", () => {
    expect(() => summarizeSliceResult(null)).not.toThrow();
    expect(() => summarizeSliceResult(undefined)).not.toThrow();
  });
});

describe("sliceStatusHint", () => {
  it("CLI 可用时无提示", () => {
    expect(sliceStatusHint({ available: true })).toBeNull();
  });

  it("CLI 未配置 / 请求失败时给中文安装提示", () => {
    const hint = sliceStatusHint({ available: false });
    expect(hint).toContain("未找到 Bambu Studio CLI");
    expect(hint).toContain("BAMBU_STUDIO_CLI");
    expect(sliceStatusHint(null)).toContain("未找到 Bambu Studio CLI");
    expect(sliceStatusHint(undefined)).toContain("未找到 Bambu Studio CLI");
  });
});
