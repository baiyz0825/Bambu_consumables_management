import { describe, expect, it } from "vitest";

import { selectionColor } from "../components/printer/twin/state-mapping";
import {
  anchorFromObject,
  cardForAnchor,
  clampCardPosition,
  CARD_SIZE
} from "../components/printer/twin/picking";

/**
 * T3-6 3D 交互纯函数测试：拾取锚点解析（`anchorFromObject`）、
 * 信息卡字段组装（`cardForAnchor`）、卡片位置钳制（`clampCardPosition`）、
 * 选中高亮色（`selectionColor`，reduced-motion 静态）。
 *
 * R3F 事件接线（onPointerDown / hover 光标 / 浮层渲染）无法单测，
 * 人工验证清单见任务汇报。
 */

/** 构造最小 Object3D 链（只有 picking 用到的字段）。 */
function node(name, userData = {}, parent = null) {
  return { name, userData, parent };
}

/** tw 快照的公共假数据（形状与 useTwinState 返回一致，只取用到的字段）。 */
const BASE_TW = {
  nozzleTemp: 220,
  bedTemp: 60,
  trayColors: ["#ff0000", "#00ff00", "#0000ff", "#8e8e93"],
  hms: { count: 0, modules: new Set(), hasKnown: false, unknown: false }
};

const BASE_EXTRAS = {
  coilIndex: null,
  nozzleTarget: 230,
  bedTarget: 55,
  stageLabel: "打印中",
  layerNum: 12,
  totalLayers: 100,
  progress: 12,
  trayNow: 1,
  trayTar: null,
  trays: [{ type: "PLA" }, { type: "PETG" }, null, null],
  hmsModules: []
};

describe("anchorFromObject", () => {
  it("沿父链命中 userData.anchor（GLB 打标记路径）", () => {
    // 命中的是锚点部件下的子网格：mesh 无标记，父节点有
    const part = node("Toolhead_Assembly", { anchor: "toolhead" });
    const mesh = node("", {}, part);
    expect(anchorFromObject(mesh)).toEqual({ anchor: "toolhead", coilIndex: null });
  });

  it("userData 标记优先于节点名归类（避免 leaf 名误归类）", () => {
    // 叶子名含 filament（ams 正则词），但父链显式标记 toolhead → 以标记为准
    const part = node("Toolhead_Assembly", { anchor: "toolhead" });
    const mesh = node("filament_sensor", {}, part);
    expect(anchorFromObject(mesh)?.anchor).toBe("toolhead");
  });

  it("收集链上的 coilIndex（AMS 料盘）并保持 anchor 解析", () => {
    const coil = node("coil", { anchor: "ams", coilIndex: 2 });
    const wire = node("wire_mesh", {}, coil);
    expect(anchorFromObject(wire)).toEqual({ anchor: "ams", coilIndex: 2 });
  });

  it("未打标记时按节点名归类兜底（GLB 裸节点）", () => {
    const mesh = node("Heatbed_Plate", {}, null);
    expect(anchorFromObject(mesh)?.anchor).toBe("bed");
    expect(anchorFromObject(node("X_axis_beam", {}, null))?.anchor).toBe("gantry");
    expect(anchorFromObject(node("touch_screen", {}, null))?.anchor).toBe("screen");
    expect(anchorFromObject(node("spool_holder", {}, null))?.anchor).toBe("ams");
  });

  it("机身件（无锚点）与非法输入返回 null", () => {
    expect(anchorFromObject(node("base_frame", {}, null))).toBeNull();
    expect(anchorFromObject(node("", {}, null))).toBeNull();
    expect(anchorFromObject(null)).toBeNull();
    expect(anchorFromObject(undefined)).toBeNull();
  });

  it("coilIndex 非法值忽略，只认非负整数", () => {
    const coil = node("coil", { anchor: "ams", coilIndex: "bad" });
    expect(anchorFromObject(coil)).toEqual({ anchor: "ams", coilIndex: null });
  });
});

describe("clampCardPosition", () => {
  it("容器内直接返回原位置", () => {
    expect(clampCardPosition(100, 80, CARD_SIZE.width, CARD_SIZE.height, 800, 420)).toEqual({
      x: 100,
      y: 80
    });
  });

  it("靠右下点击时钳回容器内（留 margin）", () => {
    const pos = clampCardPosition(790, 410, 264, 260, 800, 420);
    expect(pos.x).toBeLessThanOrEqual(800 - 264 - 10);
    expect(pos.y).toBeLessThanOrEqual(420 - 260 - 10);
  });

  it("负坐标钳到 margin 下限", () => {
    const pos = clampCardPosition(-50, -20, 264, 260, 800, 420);
    expect(pos.x).toBe(10);
    expect(pos.y).toBe(10);
  });

  it("卡片比容器大时钳在 margin 上（不溢出、不为负）", () => {
    const pos = clampCardPosition(50, 50, 264, 260, 200, 150);
    expect(pos.x).toBeGreaterThan(0);
    expect(pos.y).toBeGreaterThan(0);
    expect(pos.x).toBeLessThanOrEqual(50);
  });

  it("非法输入安全回退（NaN / 0 尺寸容器）", () => {
    expect(clampCardPosition(NaN, undefined, 264, 260, 800, 420)).toEqual({ x: 10, y: 10 });
    expect(clampCardPosition(50, 50, 264, 260, 0, 0)).toEqual({ x: 10, y: 10 });
  });
});

describe("cardForAnchor", () => {
  it("toolhead：喷嘴/热床温度 + 当前阶段", () => {
    const card = cardForAnchor("toolhead", BASE_TW, BASE_EXTRAS);
    expect(card.title).toBe("喷头");
    const values = card.rows.map((r) => r.value);
    expect(values[0]).toContain("220");
    expect(values[0]).toContain("230");
    expect(values[1]).toContain("60");
    expect(values[2]).toBe("打印中");
  });

  it("bed：当前/目标温度，目标缺失显示未设定", () => {
    const card = cardForAnchor("bed", BASE_TW, BASE_EXTRAS);
    expect(card.title).toBe("热床");
    expect(card.rows[0].value).toContain("60");
    expect(card.rows[1].value).toBe("55 ℃");
    expect(cardForAnchor("bed", BASE_TW, { ...BASE_EXTRAS, bedTarget: null }).rows[1].value).toBe("未设定");
  });

  it("ams：四个槽位（色值/类型/使用中标记）+ 换料状态", () => {
    const card = cardForAnchor("ams", BASE_TW, {
      ...BASE_EXTRAS,
      trayTar: 2,
      coilIndex: 2
    });
    expect(card.title).toBe("AMS 料仓");
    expect(card.rows).toHaveLength(5);
    // 槽 1 是当前槽（trayNow=1）
    expect(card.rows[1].value).toContain("使用中");
    expect(card.rows[1].value).toContain("PETG");
    // 槽 2 是换料目标且与点击的料盘一致 → 行高亮
    expect(card.rows[2].value).toContain("换料目标");
    expect(card.rows[2].highlight).toBe(true);
    expect(card.rows[0].highlight).toBe(false);
    // 换料状态行
    expect(card.rows[4]).toEqual({ label: "换料状态", value: "换料中 → 槽位 2" });
    // 空闲时
    const idle = cardForAnchor("ams", BASE_TW, { ...BASE_EXTRAS, coilIndex: null });
    expect(idle.rows[4].value).toBe("空闲");
  });

  it("ams：信息卡展示归一化余量百分比（T7-6）", () => {
    const card = cardForAnchor("ams", BASE_TW, {
      ...BASE_EXTRAS,
      trays: [
        { type: "PLA", remain: 75 },
        { type: "PETG", remain: 0.6 },
        { remain: -1 },
        null
      ]
    });
    expect(card.rows[0].value).toContain("75%");
    expect(card.rows[1].value).toContain("60%");
    expect(card.rows[2].value).not.toContain("%");
    expect(card.rows[3].value).not.toContain("%");
  });

  it("ams：点击的槽位行高亮（coilIndex）", () => {
    const card = cardForAnchor("ams", BASE_TW, { ...BASE_EXTRAS, coilIndex: 0 });
    expect(card.rows[0].highlight).toBe(true);
    expect(card.rows[3].highlight).toBe(false);
  });

  it("gantry：运动阶段 + 层进度（有层号用层数，否则用百分比）", () => {
    const card = cardForAnchor("gantry", BASE_TW, BASE_EXTRAS);
    expect(card.title).toBe("龙门");
    expect(card.rows[0].value).toBe("打印中");
    expect(card.rows[1].value).toBe("第 12 / 100 层");
    const noLayer = cardForAnchor("gantry", BASE_TW, { ...BASE_EXTRAS, layerNum: null, totalLayers: null });
    expect(noLayer.rows[1].value).toBe("12%");
    const nothing = cardForAnchor("gantry", BASE_TW, {
      ...BASE_EXTRAS,
      layerNum: null,
      totalLayers: null,
      progress: null
    });
    expect(nothing.rows[1].value).toBe("-");
  });

  it("screen：HMS 数量与模块列表（无故障显示无）", () => {
    const clean = cardForAnchor("screen", BASE_TW, BASE_EXTRAS);
    expect(clean.title).toBe("屏幕");
    expect(clean.rows[0]).toEqual({ label: "HMS 故障", value: "无", highlight: false });
    expect(clean.rows[1].value).toBe("-");

    const faultTw = { ...BASE_TW, hms: { count: 2, modules: new Set(["03"]), hasKnown: true, unknown: false } };
    const faultCard = cardForAnchor("screen", faultTw, { ...BASE_EXTRAS, hmsModules: ["03", "07"] });
    expect(faultCard.rows[0]).toEqual({ label: "HMS 故障", value: "2 条", highlight: true });
    expect(faultCard.rows[1].value).toBe("03 / 07");
  });

  it("未知锚点返回 null", () => {
    expect(cardForAnchor("nozzle", BASE_TW, BASE_EXTRAS)).toBeNull();
    expect(cardForAnchor(null, BASE_TW, BASE_EXTRAS)).toBeNull();
  });
});

describe("selectionColor", () => {
  it("reduced-motion 时为恒定亮度（静态高亮，拾取仍可用）", () => {
    const a = selectionColor(0, true);
    const b = selectionColor(100, true);
    expect(a.equals(b)).toBe(true);
    expect(a.getHex()).toBeGreaterThan(0);
  });

  it("正常模式下为蓝色系呼吸（r 低于 b，亮度随时间波动）", () => {
    expect(selectionColor(0, false).r).toBeLessThan(selectionColor(0, false).b);
    const low = selectionColor(Math.PI, false).getHex();
    const high = selectionColor(Math.PI / 8, false).getHex();
    expect(low).not.toBe(high);
  });
});
