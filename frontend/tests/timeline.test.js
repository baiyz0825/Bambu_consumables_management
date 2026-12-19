import { describe, expect, it } from "vitest";

import { resolvePlateChange } from "../components/printer/twin/timeline";

/**
 * T0-4 前端测试基建：只测 `timeline.js` 导出的纯函数 `resolvePlateChange`。
 * timeline.js 顶层 import 了 React 与 lib/printer-control-api（node 环境下
 * 均可安全导入，lib/api.js 对 window 有 typeof 守卫），此处不渲染组件。
 */

const baseLayerIndex = {
  count: 100,
  layers: [[], []],
  plate_changes: [
    { layer_index: 50, plate_index: 2, z: 12.5 },
    { layer_index: 80, plate_index: 3, z: 20 }
  ]
};

describe("resolvePlateChange — v2 plate_changes 精确命中", () => {
  it("当前层落在首个换盘层 → 激活，fromPlate 回退第 1 盘", () => {
    expect(resolvePlateChange(baseLayerIndex, 50)).toEqual({
      active: true,
      fromPlate: 1,
      toPlate: 2,
      layer: 50
    });
  });

  it("当前层落在第二个换盘层 → fromPlate 取上一个换盘标记的盘号", () => {
    expect(resolvePlateChange(baseLayerIndex, 80)).toEqual({
      active: true,
      fromPlate: 2,
      toPlate: 3,
      layer: 80
    });
  });

  it("非换盘层 → active false", () => {
    expect(resolvePlateChange(baseLayerIndex, 10)).toEqual({
      active: false,
      fromPlate: null,
      toPlate: null,
      layer: 10
    });
  });

  it("字符串层数 / 盘号被归一化为数字", () => {
    const li = {
      count: 100,
      layers: [],
      plate_changes: [{ layer_index: "50", plate_index: "2" }]
    };
    expect(resolvePlateChange(li, "50")).toEqual({
      active: true,
      fromPlate: 1,
      toPlate: 2,
      layer: 50
    });
  });

  it("越界 / 非法换盘标记被过滤（layer 0 与超出 count 的不算）", () => {
    const li = {
      count: 10,
      layers: [],
      plate_changes: [
        { layer_index: 0, plate_index: 2 },
        { layer_index: 150, plate_index: 3 }
      ]
    };
    expect(resolvePlateChange(li, 1)).toMatchObject({ active: false });
  });
});

describe("resolvePlateChange — 回退 layer_meta", () => {
  const metaIndex = {
    count: 10,
    layers: [],
    layer_meta: Array.from({ length: 10 }, (_, i) => ({ is_plate_change: i === 4 }))
  };

  it("v2 缺失但 layer_meta 标记换盘层 → 激活但报不出盘号", () => {
    expect(resolvePlateChange(metaIndex, 5)).toEqual({
      active: true,
      fromPlate: null,
      toPlate: null,
      layer: 5
    });
  });

  it("layer_meta 未标记的层 → active false", () => {
    expect(resolvePlateChange(metaIndex, 1)).toEqual({
      active: false,
      fromPlate: null,
      toPlate: null,
      layer: 1
    });
  });

  it("v2 plate_changes 为空数组时同样回退 layer_meta", () => {
    expect(resolvePlateChange({ ...metaIndex, plate_changes: [] }, 5)).toMatchObject({
      active: true,
      layer: 5
    });
  });

  it("后端首盘标记（layer_meta[0] = true）不会被当成换盘", () => {
    const singlePlate = {
      count: 3,
      layers: [[], [], []],
      plate_changes: [],
      layer_meta: [
        { is_plate_change: true },
        { is_plate_change: false },
        { is_plate_change: false }
      ]
    };
    expect(resolvePlateChange(singlePlate, 1)).toEqual({
      active: false,
      fromPlate: null,
      toPlate: null,
      layer: 1
    });
    expect(resolvePlateChange(singlePlate, 2)).toMatchObject({ active: false });

    const multiPlate = {
      count: 3,
      layers: [[], [], []],
      plate_changes: [],
      layer_meta: [
        { is_plate_change: true },
        { is_plate_change: false },
        { is_plate_change: true }
      ]
    };
    expect(resolvePlateChange(multiPlate, 1)).toMatchObject({ active: false });
    expect(resolvePlateChange(multiPlate, 3)).toMatchObject({ active: true, layer: 3 });
  });
});

describe("resolvePlateChange — 无数据 / 非法输入", () => {
  it("payload 缺失（null / 非对象）→ null", () => {
    expect(resolvePlateChange(null, 1)).toBeNull();
    expect(resolvePlateChange(undefined, 1)).toBeNull();
    expect(resolvePlateChange(42, 1)).toBeNull();
  });

  it("当前层非法（null / 越界 / 0）→ null", () => {
    expect(resolvePlateChange(baseLayerIndex, null)).toBeNull();
    expect(resolvePlateChange(baseLayerIndex, 0)).toBeNull();
    expect(resolvePlateChange(baseLayerIndex, 101)).toBeNull();
  });

  it("count 缺失时回退 layers 行数", () => {
    const li = { layers: [[], [], []], plate_changes: [{ layer_index: 2, plate_index: 2 }] };
    expect(resolvePlateChange(li, 2)).toMatchObject({ active: true, toPlate: 2, layer: 2 });
    expect(resolvePlateChange(li, 4)).toBeNull();
  });

  it("只有 count 的极简 payload → active false（基础进度条场景）", () => {
    expect(resolvePlateChange({ count: 10 }, 3)).toEqual({
      active: false,
      fromPlate: null,
      toPlate: null,
      layer: 3
    });
  });
});
