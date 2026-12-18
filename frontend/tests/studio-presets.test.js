import { describe, expect, it } from "vitest";

import {
  STUDIO_CATEGORIES,
  formatPresetMtime,
  formatPresetSize,
  formatPresetValue,
  previewKeys,
  translateWouldLabels
} from "../lib/studio-api";

/**
 * T4-6 Studio 预设同步：只测纯函数（预览键提取、mtime/大小格式化、
 * would_* 标签翻译），不渲染 React 组件（vitest 为 node 环境，无 jsdom）。
 */

const SAMPLE_PRESET = {
  name: "Tinmorry",
  from: "system",
  inherits: "GFSG99_03",
  filament_flow_ratio: 0.98,
  nozzle_temperature_range_high: 240,
  version: "02.08.02.61",
  supertack_plate_temp: [45, 50, 55]
};

describe("previewKeys", () => {
  it("取前 N 个键并保持 JSON 原始键序", () => {
    const rows = previewKeys(SAMPLE_PRESET, 3);
    expect(rows.map(([key]) => key)).toEqual(["name", "from", "inherits"]);
    expect(rows[0]).toEqual(["name", "Tinmorry"]);
    expect(rows[2]).toEqual(["inherits", "GFSG99_03"]);
  });

  it("数值键格式化为字符串", () => {
    const rows = previewKeys(SAMPLE_PRESET, 20);
    const flow = rows.find(([key]) => key === "filament_flow_ratio");
    expect(flow).toEqual(["filament_flow_ratio", "0.98"]);
  });

  it("对象 / 数组值 JSON 压缩展示", () => {
    const rows = previewKeys(SAMPLE_PRESET, 20);
    const temps = rows.find(([key]) => key === "supertack_plate_temp");
    expect(temps[1]).toBe("[45,50,55]");
  });

  it("超长值截断并加省略号", () => {
    const rows = previewKeys({ long: "x".repeat(100) }, 1);
    expect(rows[0][1].length).toBeLessThanOrEqual(60);
    expect(rows[0][1].endsWith("…")).toBe(true);
  });

  it("limit 边界与非法输入", () => {
    expect(previewKeys(SAMPLE_PRESET, 0)).toEqual([]);
    expect(previewKeys(null, 20)).toEqual([]);
    expect(previewKeys([1, 2], 20)).toEqual([]);
  });
});

describe("formatPresetValue", () => {
  it("字符串原样 / null 与 undefined 如实展示", () => {
    expect(formatPresetValue("PLA")).toBe("PLA");
    expect(formatPresetValue(null)).toBe("null");
    expect(formatPresetValue(undefined)).toBe("undefined");
  });
});

describe("formatPresetMtime", () => {
  it("非法值返回「—」", () => {
    expect(formatPresetMtime(null)).toBe("—");
    expect(formatPresetMtime(0)).toBe("—");
    expect(formatPresetMtime(Number.NaN)).toBe("—");
  });

  it("秒级 mtime 转为本地时间（含日期）", () => {
    // 固定 UTC 时间：2026-12-18T12:00:00Z
    const text = formatPresetMtime(1766065200);
    expect(text).toMatch(/2026|12/);
  });
});

describe("formatPresetSize", () => {
  it("字节 / KB / MB 分档", () => {
    expect(formatPresetSize(565)).toBe("565 B");
    expect(formatPresetSize(2048)).toBe("2.0 KB");
    expect(formatPresetSize(2 * 1024 * 1024)).toBe("2.0 MB");
    expect(formatPresetSize(-1)).toBe("—");
  });
});

describe("translateWouldLabels", () => {
  it("would_* 键翻译为中文，未知键保留原样", () => {
    const details = [
      ["would_category", "filament"],
      ["would_preset", "Tinmorry"],
      ["would_backup", "x.bak"],
      ["would_unknown", "1"]
    ];
    expect(translateWouldLabels(details)).toEqual([
      ["预设类别", "filament"],
      ["预设名", "Tinmorry"],
      ["备份文件", "x.bak"],
      ["would_unknown", "1"]
    ]);
  });

  it("空输入安全", () => {
    expect(translateWouldLabels(null)).toEqual([]);
  });
});

describe("STUDIO_CATEGORIES", () => {
  it("四个类别与后端口径一致", () => {
    expect(STUDIO_CATEGORIES.map((item) => item.key)).toEqual([
      "filament",
      "print",
      "machine",
      "printer"
    ]);
  });
});
