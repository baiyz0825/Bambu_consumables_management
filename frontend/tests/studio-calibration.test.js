import { describe, expect, it } from "vitest";

import {
  CALIBRATION_FIELDS,
  CALIBRATION_TYPES,
  calibrationTypeLabel,
  extractCalibrationValue,
  fieldsForCalibrationType,
  formatCalibrationTime,
  formatCalibrationValue,
  summarizeCalibrationChanges,
  translateWouldLabels,
  validateCalibrationInputs
} from "../lib/studio-api";

/**
 * T7-4 校准回写前端纯函数测试：字段白名单 / 输入校验 / 当前值解析 /
 * 记录变更摘要 / 确认弹窗标签。不渲染 React 组件（node 环境）。
 */

describe("校准字段白名单", () => {
  it("与后端口径一致：4 个温度字段、1 个流量、1 个 PA", () => {
    expect(CALIBRATION_FIELDS.map((field) => field.key)).toEqual([
      "nozzle_temperature",
      "nozzle_temperature_initial_layer",
      "nozzle_temperature_range_low",
      "nozzle_temperature_range_high",
      "filament_flow_ratio",
      "pressure_advance"
    ]);
    const groups = CALIBRATION_FIELDS.reduce((acc, field) => {
      acc[field.group] = (acc[field.group] ?? 0) + 1;
      return acc;
    }, {});
    expect(groups).toEqual({ temperature: 4, flow: 1, pressure_advance: 1 });
  });

  it("CALIBRATION_TYPES 提供表单可选类型", () => {
    expect(CALIBRATION_TYPES.map((item) => item.key)).toEqual([
      "temperature",
      "flow",
      "pressure_advance",
      "combined"
    ]);
  });

  it("按类型筛选字段", () => {
    expect(fieldsForCalibrationType("temperature").every((f) => f.group === "temperature")).toBe(true);
    expect(fieldsForCalibrationType("temperature")).toHaveLength(4);
    expect(fieldsForCalibrationType("flow").map((f) => f.key)).toEqual(["filament_flow_ratio"]);
    expect(fieldsForCalibrationType("pressure_advance").map((f) => f.key)).toEqual([
      "pressure_advance"
    ]);
    expect(fieldsForCalibrationType("combined")).toHaveLength(6);
    expect(fieldsForCalibrationType("unknown")).toEqual([]);
  });
});

describe("extractCalibrationValue", () => {
  it("兼容真实 Studio 字符串数组与标量", () => {
    expect(extractCalibrationValue({ nozzle_temperature: ["240"] }, "nozzle_temperature")).toBe(240);
    expect(
      extractCalibrationValue({ filament_flow_ratio: ["0.92", "0.92"] }, "filament_flow_ratio")
    ).toBe(0.92);
    expect(extractCalibrationValue({ pressure_advance: 0.02 }, "pressure_advance")).toBe(0.02);
    expect(extractCalibrationValue({ pressure_advance: "0.025" }, "pressure_advance")).toBe(0.025);
  });

  it("缺失 / 空数组 / 非数字返回 null", () => {
    expect(extractCalibrationValue({}, "nozzle_temperature")).toBeNull();
    expect(extractCalibrationValue({ nozzle_temperature: [] }, "nozzle_temperature")).toBeNull();
    expect(
      extractCalibrationValue({ nozzle_temperature: ["abc"] }, "nozzle_temperature")
    ).toBeNull();
    expect(extractCalibrationValue(null, "nozzle_temperature")).toBeNull();
  });
});

describe("validateCalibrationInputs", () => {
  it("空白字段跳过，其余转成数字", () => {
    const { values, errors } = validateCalibrationInputs(
      {
        nozzle_temperature: " 235 ",
        nozzle_temperature_initial_layer: "",
        filament_flow_ratio: "0.97"
      },
      fieldsForCalibrationType("combined")
    );
    expect(errors).toEqual({});
    expect(values).toEqual({ nozzle_temperature: 235, filament_flow_ratio: 0.97 });
  });

  it("全空提示至少填写一个字段", () => {
    const { values, errors } = validateCalibrationInputs({}, fieldsForCalibrationType("temperature"));
    expect(values).toEqual({});
    expect(errors._form).toContain("至少填写");
  });

  it("非数字 / 非整数温度 / 越界值报错", () => {
    const fields = fieldsForCalibrationType("combined");
    const { values, errors } = validateCalibrationInputs(
      {
        nozzle_temperature: "235.5",
        nozzle_temperature_initial_layer: "abc",
        nozzle_temperature_range_low: "100",
        filament_flow_ratio: "1.6",
        pressure_advance: "0.21"
      },
      fields
    );
    expect(values).toEqual({});
    expect(errors.nozzle_temperature).toContain("整数");
    expect(errors.nozzle_temperature_initial_layer).toContain("数字");
    expect(errors.nozzle_temperature_range_low).toContain("150–350 °C");
    expect(errors.filament_flow_ratio).toContain("0.5–1.5");
    expect(errors.pressure_advance).toContain("0–0.2");
  });

  it("边界值合法（含 0）", () => {
    const { values, errors } = validateCalibrationInputs(
      {
        nozzle_temperature: "150",
        nozzle_temperature_range_high: "350",
        filament_flow_ratio: "0.5",
        pressure_advance: "0"
      },
      fieldsForCalibrationType("combined")
    );
    expect(errors).toEqual({});
    expect(values).toEqual({
      nozzle_temperature: 150,
      nozzle_temperature_range_high: 350,
      filament_flow_ratio: 0.5,
      pressure_advance: 0
    });
  });
});

describe("formatCalibrationValue / summarizeCalibrationChanges", () => {
  const fields = CALIBRATION_FIELDS;

  it("格式化空值与带单位数值", () => {
    const temp = fields.find((f) => f.key === "nozzle_temperature");
    const flow = fields.find((f) => f.key === "filament_flow_ratio");
    expect(formatCalibrationValue(null, temp)).toBe("—");
    expect(formatCalibrationValue(240, temp)).toBe("240 °C");
    expect(formatCalibrationValue("235.0", temp)).toBe("235 °C");
    expect(formatCalibrationValue(0.98, flow)).toBe("0.98");
    expect(formatCalibrationValue(0, flow)).toBe("0");
  });

  it("按白名单顺序生成前后变更行，缺失前值显示 —", () => {
    const rows = summarizeCalibrationChanges({
      before: { nozzle_temperature: 240.0, pressure_advance: null },
      after: { nozzle_temperature: 235.0, pressure_advance: 0.025 }
    });
    expect(rows.map((row) => row.key)).toEqual(["nozzle_temperature", "pressure_advance"]);
    expect(rows[0]).toMatchObject({
      label: "喷嘴温度",
      beforeText: "240 °C",
      afterText: "235 °C",
      text: "240 °C → 235 °C"
    });
    expect(rows[1]).toMatchObject({
      label: "压力提前量（PA）",
      beforeText: "—",
      afterText: "0.025",
      text: "— → 0.025"
    });
  });

  it("类型标签与时间格式化", () => {
    expect(calibrationTypeLabel("temperature")).toBe("温度");
    expect(calibrationTypeLabel("combined")).toBe("组合");
    expect(calibrationTypeLabel("other")).toBe("其他");
    expect(calibrationTypeLabel("custom")).toBe("custom");
    expect(formatCalibrationTime(null)).toBe("—");
    expect(formatCalibrationTime("not-a-date")).toBe("—");
    expect(formatCalibrationTime("2026-12-19T12:00:00+00:00")).not.toBe("—");
  });
});

describe("translateWouldLabels（T7-4 新增键）", () => {
  it("校准写回与回滚的 would_* 键翻译为中文", () => {
    expect(
      translateWouldLabels([
        ["would_calibration_id", "abc"],
        ["would_calibration_type", "温度"],
        ["would_changes", "喷嘴温度：240 °C → 235 °C"],
        ["would_note", "—"]
      ])
    ).toEqual([
      ["校准记录", "abc"],
      ["校准类型", "温度"],
      ["字段变化", "喷嘴温度：240 °C → 235 °C"],
      ["备注", "—"]
    ]);
  });
});
