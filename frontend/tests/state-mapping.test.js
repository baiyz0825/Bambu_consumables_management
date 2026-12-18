import { describe, expect, it } from "vitest";

import {
  fanRatio,
  heatColor,
  HMS_MODULES,
  normalizeTrayColor,
  printPose,
  resolveHms
} from "../components/printer/twin/state-mapping";
import { A1_GEOMETRY } from "../components/printer/twin/model-manifest";

/**
 * T0-4 前端测试基建：只测 `state-mapping.js` 的纯函数，
 * 不 import 任何 React 组件 / Canvas 代码。
 */

describe("heatColor", () => {
  it("低温（0℃ 及以下钳到 0）回冷灰", () => {
    const cold = "#5d6470";
    expect(heatColor(0).getHexString()).toBe(cold.slice(1));
    expect(heatColor(-10).getHexString()).toBe(cold.slice(1));
    expect(heatColor(Number.NaN).getHexString()).toBe(cold.slice(1));
  });

  it("中温（半程 140℃）到暖橙", () => {
    expect(heatColor(140).getHexString()).toBe("ff8a3d");
  });

  it("高温（280℃ 满量程）到红", () => {
    expect(heatColor(280).getHexString()).toBe("ff3b30");
  });

  it("超界钳位（>280 仍为红）", () => {
    expect(heatColor(500).getHexString()).toBe("ff3b30");
  });

  it("升温方向红色通道单调不减", () => {
    const r0 = heatColor(0).r;
    const r1 = heatColor(70).r;
    const r2 = heatColor(280).r;
    expect(r0).toBeLessThanOrEqual(r1);
    expect(r1).toBeLessThanOrEqual(r2);
  });
});

describe("fanRatio", () => {
  it(">100 按 0-255 原始值折算", () => {
    expect(fanRatio({ cooling_fan_speed: 255 })).toBeCloseTo(1);
    expect(fanRatio({ cooling_fan_speed: 8192 })).toBeCloseTo(8192 / 255);
  });

  it("<=100 按 0-100 百分比折算", () => {
    expect(fanRatio({ cooling_fan_speed: 100 })).toBeCloseTo(1);
    expect(fanRatio({ cooling_fan_speed: 50 })).toBeCloseTo(0.5);
    expect(fanRatio({ cooling_fan_speed: 0 })).toBeCloseTo(0);
  });

  it("缺省 / 非法值回退 0", () => {
    expect(fanRatio({})).toBe(0);
    expect(fanRatio({ cooling_fan_speed: null })).toBe(0);
    expect(fanRatio(undefined)).toBe(0);
  });
});

describe("normalizeTrayColor", () => {
  it("RRGGBBAA → #RRGGBB（去 alpha）", () => {
    expect(normalizeTrayColor("AABBCCFF")).toBe("#AABBCC");
    expect(normalizeTrayColor("AABBCC")).toBe("#AABBCC");
  });

  it("容忍 # 前缀与首尾空白", () => {
    expect(normalizeTrayColor("#aabbccdd")).toBe("#aabbcc");
    expect(normalizeTrayColor("  AABBCC  ")).toBe("#AABBCC");
  });

  it("非法值回退 fallback", () => {
    expect(normalizeTrayColor("abc")).toBe("#8e8e93");
    expect(normalizeTrayColor("abc", "#123456")).toBe("#123456");
    expect(normalizeTrayColor(null)).toBe("#8e8e93");
    expect(normalizeTrayColor(123456)).toBe("#8e8e93");
    expect(normalizeTrayColor(undefined, "#00ff00")).toBe("#00ff00");
  });
});

describe("HMS_MODULES / resolveHms", () => {
  it("模块号常量与已知集合一致", () => {
    expect(HMS_MODULES).toEqual({ motion: "03", mainboard: "05", ams: "07", vision: "0C" });
  });

  it("AMS 故障（07）归类为已知模块", () => {
    const r = resolveHms({ hms: [{ module: "07" }] });
    expect(r.count).toBe(1);
    expect(r.modules.has("07")).toBe(true);
    expect(r.hasKnown).toBe(true);
    expect(r.unknown).toBe(false);
  });

  it("运动控制（03）与主板（05）也归已知", () => {
    expect(resolveHms({ hms: [{ module: "03" }] }).hasKnown).toBe(true);
    expect(resolveHms({ hms: [{ module: "05" }] }).hasKnown).toBe(true);
  });

  it("模块号大小写不敏感（0c 小写也归一为大写）", () => {
    expect(resolveHms({ hms: [{ module: "0c" }] }).modules.has("0C")).toBe(true);
  });

  it("未知模块号（含视觉 0C，不在整机告警集合内）→ unknown 整机告警", () => {
    const r = resolveHms({ hms: [{ module: "0C000001" }] });
    expect(r.count).toBe(1);
    expect(r.hasKnown).toBe(false);
    expect(r.unknown).toBe(true);
  });

  it("无故障 / 非 hms 结构：count 0、unknown false", () => {
    expect(resolveHms({})).toEqual({
      count: 0,
      modules: new Set(),
      hasKnown: false,
      unknown: false
    });
    expect(resolveHms({ hms: "bad" }).count).toBe(0);
  });

  it("多故障条目按模块集合聚合", () => {
    const r = resolveHms({ hms: [{ module: "07" }, { module: "03" }, { module: "03" }] });
    expect(r.count).toBe(3);
    expect(r.modules).toEqual(new Set(["07", "03"]));
    expect(r.hasKnown).toBe(true);
    expect(r.unknown).toBe(false);
  });
});

describe("printPose", () => {
  // 行格式：[打印件高度, x0, x1, y0, y1]（层 bbox，盘面坐标 0..256，床中心 128）
  const rows = [
    [20, 30, 100, 40, 90],
    [60, 20, 200, 10, 240],
    [90, 50, 60, 50, 60]
  ];
  const G = A1_GEOMETRY;
  const S = G.standbyPose;
  const allFinite = (pose) =>
    ["layerZ", "toolX", "bedY", "partH"].every((k) => Number.isFinite(pose[k]));

  const twLayer = (overrides = {}) => ({
    layer: 2,
    phase: "running",
    running: true,
    clamped: 0.5,
    ...overrides
  });

  // printPose 的 layerIndex 参数是含 layers 数组的 payload，不是裸行数组
  const layerIndex = { layers: rows };

  it("有层索引且打印中：返回合法数值且不 NaN（timeS=0 停在 bbox 起点）", () => {
    const pose = printPose(twLayer(), layerIndex, 0);
    expect(allFinite(pose)).toBe(true);
    expect(pose.fromIndex).toBe(true);
    expect(pose.running).toBe(true);
    expect(pose.layerZ).toBe(rows[1][0]);
    expect(pose.partH).toBe(rows[1][0]);
    expect(pose.toolX).toBeCloseTo(rows[1][1] - G.bedCenter);
    expect(pose.bedY).toBeCloseTo(-(rows[1][3] - G.bedCenter));
  });

  it("打印中随时间推进仍全为有限数值", () => {
    for (const t of [0.5, 3, 12.7]) {
      const pose = printPose(twLayer(), layerIndex, t);
      expect(allFinite(pose)).toBe(true);
      expect(pose.running).toBe(true);
      expect(pose.layerZ).toBe(rows[1][0]);
    }
  });

  it("paused 冻结：running=false，位置停在冻结点且不 NaN", () => {
    // 先用 running(timeS=0) 把模块级扫描相位显式归零，再触发 paused 冻结
    printPose(twLayer(), layerIndex, 0);
    const pose = printPose(twLayer({ phase: "paused", running: false }), layerIndex, 99);
    expect(allFinite(pose)).toBe(true);
    expect(pose.fromIndex).toBe(true);
    expect(pose.running).toBe(false);
    expect(pose.layerZ).toBe(rows[1][0]);
    // 冻结点 = 相位 0 处的 bbox 起点（非换盘侧，仍是盘面坐标）
    expect(pose.toolX).toBeCloseTo(rows[1][1] - G.bedCenter);
    expect(pose.bedY).toBeCloseTo(-(rows[1][3] - G.bedCenter));
  });

  it("finished / 空闲回待机位", () => {
    const pose = printPose(twLayer({ phase: "finished", running: false }), layerIndex, 1);
    expect(pose.running).toBe(false);
    expect(pose.toolX).toBe(S.toolX);
    expect(pose.bedY).toBe(S.bedY);
    expect(pose.layerZ).toBe(S.layerZ);
    expect(pose.partH).toBe(rows[1][0]); // 打印件保持完整高度
  });

  it("plateChange：喷头移向 AMS 侧（toolX = plateChangePose.toolX），热床不动", () => {
    const pose = printPose(twLayer(), layerIndex, 1, { plateChange: true });
    expect(pose.toolX).toBe(G.plateChangePose.toolX);
    expect(pose.bedY).toBe(0);
    expect(pose.fromIndex).toBe(true);
  });

  it("无层号但有进度且有层索引：按进度比例取层行，XY 停待机位", () => {
    const pose = printPose(twLayer({ layer: null, clamped: 0.5 }), layerIndex, 0);
    expect(pose.fromIndex).toBe(false);
    expect(pose.running).toBe(true);
    expect(pose.layerZ).toBe(rows[1][0]); // round(0.5*3)-1 = 1
    expect(pose.partH).toBe(rows[1][0]);
    expect(pose.toolX).toBe(S.toolX);
    expect(pose.bedY).toBe(S.bedY);
  });

  it("无层索引但 clamped>0：层高按进度线性估算且全为有限数值", () => {
    const pose = printPose(twLayer({ layer: null }), { layers: [] }, 0);
    expect(pose.fromIndex).toBe(false);
    expect(allFinite(pose)).toBe(true);
    expect(pose.layerZ).toBeCloseTo(G.idleLayerZ.min + 0.5 * (G.buildVolume - G.idleLayerZ.margin));
    expect(pose.partH).toBeCloseTo(0.5 * G.partBlockHeight);
  });

  it("无进度：整体待机位静止", () => {
    const pose = printPose(twLayer({ layer: null, clamped: 0 }), { layers: [] }, 0);
    expect(pose.fromIndex).toBe(false);
    expect(pose.toolX).toBe(S.toolX);
    expect(pose.bedY).toBe(S.bedY);
    expect(pose.layerZ).toBe(S.layerZ);
    expect(pose.partH).toBe(0);
  });
});
