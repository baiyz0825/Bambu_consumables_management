import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import { coilGroupTransform } from "../components/printer/twin/ams-lite-glb-core";
import {
  AMS_LITE_COIL_COUNT,
  AMS_LITE_COIL_NAMES,
  MODEL_REGISTRY,
  classifyAnchorName,
  collectAmsLiteCoilGroups,
  parseAmsLiteCoilIndex,
  resolveAccessoryPlan,
  resolveModelEntry
} from "../components/printer/twin/model-manifest";
import { ModelBoundary } from "../components/printer/twin/model-boundary";
import {
  HMS_MODULES,
  coilRemainScale,
  coilStates,
  trayRemains
} from "../components/printer/twin/state-mapping";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const AMS_GLB = path.join(ROOT, "public", "models", "ams-lite-sculta.glb");

function parseGlb(filePath) {
  const buf = readFileSync(filePath);
  expect(buf.toString("ascii", 0, 4)).toBe("glTF");
  expect(buf.readUInt32LE(4)).toBe(2);
  const jsonLength = buf.readUInt32LE(12);
  return JSON.parse(buf.slice(20, 20 + jsonLength).toString("utf8"));
}

function coilBounds(json, index) {
  const ams = json.nodes.find((node) => node.name === "ams");
  const groupIndex = (ams?.children ?? []).find((child) => json.nodes[child]?.name === `coil_${index}`);
  expect(groupIndex, `缺少 coil_${index} 分组`).toBeDefined();
  const group = json.nodes[groupIndex];
  const meshIndex = (group.children ?? [])[0];
  const node = json.nodes[meshIndex];
  const prim = json.meshes[node.mesh].primitives[0];
  const pos = json.accessors[prim.attributes.POSITION];
  const translate = node.translation ?? [0, 0, 0];
  return {
    min: pos.min.map((v, i) => v + translate[i]),
    max: pos.max.map((v, i) => v + translate[i]),
    size: pos.max.map((v, i) => v - pos.min[i])
  };
}

describe("T7-6 AMS Lite Sculta GLB 模型契约", () => {
  it("资产存在，根节点与子节点符合 ams/frame/coil_0..3 契约", () => {
    expect(existsSync(AMS_GLB)).toBe(true);
    const json = parseGlb(AMS_GLB);
    expect(json.asset?.version).toBe("2.0");

    const ams = json.nodes.find((node) => node.name === "ams");
    expect(ams).toBeTruthy();
    expect(classifyAnchorName(ams.name)).toBe("ams");
    const children = (ams.children ?? []).map((index) => json.nodes[index]?.name);
    expect(children).toContain("frame");
    for (const name of AMS_LITE_COIL_NAMES) expect(children).toContain(name);
    expect(AMS_LITE_COIL_COUNT).toBe(4);
  });

  it("四个 coil 节点为 2×2 布局（左右两列 × 前后两排），径向 XY、轴线 Z", () => {
    const json = parseGlb(AMS_GLB);
    const centers = [];
    for (let i = 0; i < AMS_LITE_COIL_COUNT; i += 1) {
      const box = coilBounds(json, i);
      // 料卷沿 Z 轴：盘宽 42mm，径向直径 181mm（Sculta 导出按米、Y-up）。
      expect(box.size[0]).toBeCloseTo(0.181, 2);
      expect(box.size[1]).toBeCloseTo(0.181, 2);
      expect(box.size[2]).toBeCloseTo(0.042, 2);
      centers.push(box.min.map((v, axis) => (v + box.max[axis]) / 2));
    }
    // 左列（coil_0/1）X=-98.5，右列（coil_2/3）X=+98.5；前排 Z=+68.75，后排 Z=-68.75。
    for (const index of [0, 1]) expect(centers[index][0]).toBeCloseTo(-0.0985, 3);
    for (const index of [2, 3]) expect(centers[index][0]).toBeCloseTo(0.0985, 3);
    for (const index of [0, 2]) expect(centers[index][2]).toBeCloseTo(0.06875, 3);
    for (const index of [1, 3]) expect(centers[index][2]).toBeCloseTo(-0.06875, 3);
    for (const center of centers) expect(center[1]).toBeCloseTo(0.169, 3);
    expect(new Set(centers.map((center) => center[0].toFixed(3))).size).toBe(2);
    expect(new Set(centers.map((center) => center[2].toFixed(3))).size).toBe(2);
  });

  it("精确解析 coil_0..3，并优先收集外层分组而不是子网格", () => {
    expect(parseAmsLiteCoilIndex("coil_0")).toBe(0);
    expect(parseAmsLiteCoilIndex("coil_3")).toBe(3);
    expect(parseAmsLiteCoilIndex("coil_4")).toBeNull();
    expect(parseAmsLiteCoilIndex("spool_0")).toBeNull();

    const leaf = { name: "coil_2", children: [] };
    const outer = { name: "coil_2", children: [leaf] };
    const root = {
      name: "ams",
      children: [
        { name: "frame", children: [] },
        outer,
        { name: "coil_0", children: [{ name: "coil_0", children: [] }] }
      ]
    };
    const groups = collectAmsLiteCoilGroups(root);
    expect(groups).toHaveLength(4);
    expect(groups[0]?.name).toBe("coil_0");
    expect(groups[2]).toBe(outer);
    expect(groups[1]).toBeNull();
    expect(groups[3]).toBeNull();
  });

  it("A1 / A1 mini 首选 AMS GLB，P1 / X1 保持标准 AMS 参数化模型", () => {
    for (const id of ["a1", "a1mini"]) {
      const entry = MODEL_REGISTRY[id];
      expect(entry.ams.kind).toBe("lite");
      expect(entry.ams.glbPath).toBe("/models/ams-lite-sculta.glb");
      expect(entry.ams.glbScale).toBeGreaterThan(0);
      expect(existsSync(path.join(ROOT, "public", entry.ams.glbPath.replace(/^\//, "")))).toBe(true);
      expect(resolveAccessoryPlan(entry, { glbAvailable: true })).toEqual({
        kind: "glb",
        glbPath: "/models/ams-lite-sculta.glb"
      });
      expect(resolveAccessoryPlan(entry, { glbAvailable: false })).toEqual({
        kind: "lite",
        glbPath: null
      });
    }

    // T7-11 GLB 按官方 397×208×342mm 1:1 建模、以米导出；挂载只做 m→mm。
    expect(MODEL_REGISTRY.a1.ams.glbScale).toBe(1000);
    expect(MODEL_REGISTRY.a1mini.ams.glbScale).toBe(1000);
    expect(MODEL_REGISTRY.a1.ams.scale).toBe(1);
    expect(MODEL_REGISTRY.a1mini.ams.scale).toBe(1);
    expect(MODEL_REGISTRY.a1.ams.position).toEqual([420, 0, -70]);
    expect(MODEL_REGISTRY.a1mini.ams.position).toEqual([378, 0, -58]);

    for (const id of ["p1", "x1"]) {
      expect(resolveAccessoryPlan(MODEL_REGISTRY[id], { glbAvailable: true })).toEqual({
        kind: "standard",
        glbPath: null
      });
    }
    expect(resolveAccessoryPlan(resolveModelEntry("unknown"), { glbAvailable: true }).kind).toBe("glb");
    expect(resolveAccessoryPlan({ ams: { kind: "unknown" } }, { glbAvailable: true })).toEqual({
      kind: "none",
      glbPath: null
    });
  });

  it("GLB 加载失败时 ModelBoundary 渲染参数化 AMS 回退", () => {
    const boundary = new ModelBoundary({
      children: "ams-lite-glb",
      fallback: "ams-lite-parametric"
    });
    expect(boundary.render()).toBe("ams-lite-glb");
    expect(ModelBoundary.getDerivedStateFromError(new Error("corrupt glb"))).toEqual({
      failed: true
    });
    boundary.state = ModelBoundary.getDerivedStateFromError(new Error("corrupt glb"));
    expect(boundary.render()).toBe("ams-lite-parametric");
  });
});

describe("T7-6 AMS 余量 / 换料 / 故障映射", () => {
  it("trayRemains 统一百分比并忽略非法余量", () => {
    expect(
      trayRemains({
        ams_trays: [
          { remain: 90 },
          { remain: 0.6 },
          { remain: 0 },
          { remain: 150 }
        ]
      })
    ).toEqual([90, 60, 0, null]);
    expect(trayRemains({ ams_trays: [{ remain: "75" }, null, undefined, { remain: -1 }] })).toEqual([
      75,
      null,
      null,
      null
    ]);
    expect(trayRemains({})).toEqual([null, null, null, null]);
  });

  it("coilRemainScale 在 0..100% 之间线性映射到 0.5..1，未知保持 1", () => {
    expect(coilRemainScale(null)).toBe(1);
    expect(coilRemainScale(undefined)).toBe(1);
    expect(coilRemainScale(Number.NaN)).toBe(1);
    expect(coilRemainScale(0)).toBe(0.5);
    expect(coilRemainScale(50)).toBe(0.75);
    expect(coilRemainScale(100)).toBe(1);
    expect(coilRemainScale(120)).toBe(1);
    expect(coilRemainScale(-20)).toBe(0.5);
  });

  it("正常状态写入颜色/余量缩放，低料提升静态亮度", () => {
    const tw = {
      trayColors: ["#ff0000", "#00ff00", "#0000ff", "#cccccc"],
      trayRemains: [90, 10, null, 100],
      targetTray: null,
      hms: { count: 0, hasKnown: false, modules: new Set() }
    };
    const states = coilStates(tw, 0);
    expect(states).toHaveLength(4);
    expect(states[0]).toMatchObject({ remainPct: 90, scale: 0.95, low: false, intensity: 0.12 });
    expect(states[1]).toMatchObject({ remainPct: 10, scale: 0.55, low: true, intensity: 0.28 });
    expect(states[2]).toMatchObject({ remainPct: null, scale: 1, low: false, intensity: 0.12 });
    expect(states[0].emissive.getHexString()).toBe("ff0000");
    expect(states[3].scale).toBe(1);
  });

  it("换料目标槽脉冲高亮，不改变余量缩放", () => {
    const tw = {
      trayColors: ["#ff0000", "#00ff00", "#0000ff", "#cccccc"],
      trayRemains: [80, 70, 60, 50],
      targetTray: 2,
      hms: { count: 0, hasKnown: false, modules: new Set() }
    };
    const paused = coilStates(tw, 0);
    const peak = coilStates(tw, Math.PI / 12);
    expect(paused[2].intensity).toBeCloseTo(0.5);
    expect(peak[2].intensity).toBeCloseTo(0.8);
    expect(paused[2].scale).toBeCloseTo(0.8);
    expect(paused[0].intensity).toBe(0.12);
  });

  it("HMS 07 或未知模块使四卷红色故障脉冲；HMS 03 不影响 AMS", () => {
    const base = {
      trayColors: ["#ff0000", "#00ff00", "#0000ff", "#cccccc"],
      trayRemains: [90, 80, 70, 60],
      targetTray: 1
    };
    const amsFault = coilStates(
      {
        ...base,
        hms: { count: 1, hasKnown: true, modules: new Set([HMS_MODULES.ams]) }
      },
      0
    );
    for (const state of amsFault) {
      expect(state.intensity).toBe(1);
      expect(state.emissive.r).toBeCloseTo(0.4);
      expect(state.emissive.g).toBe(0);
      expect(state.emissive.b).toBe(0);
    }

    const motionOnly = coilStates(
      {
        ...base,
        hms: { count: 1, hasKnown: true, modules: new Set([HMS_MODULES.motion]) }
      },
      0
    );
    expect(motionOnly[0].emissive.getHexString()).toBe("ff0000");
    expect(motionOnly[1].intensity).toBeCloseTo(0.5);

    const unknown = coilStates(
      {
        ...base,
        hms: { count: 1, hasKnown: false, modules: new Set(["18"]) }
      },
      0
    );
    expect(unknown.every((state) => state.intensity === 1)).toBe(true);
    expect(unknown[0].emissive.r).toBeGreaterThan(0);
    expect(unknown[0].emissive.g).toBe(0);
  });

  it("余量缩放围绕料卷包围盒中心按 X/Y 径向缩放，不改变 Z 轴厚度", () => {
    const basePosition = { x: 0, y: 0, z: 0 };
    const baseScale = { x: 1, y: 1, z: 1 };
    const center = { x: 0.08, y: 0.25, z: 0.097 };

    expect(coilGroupTransform(basePosition, baseScale, center, 1)).toEqual({
      position: basePosition,
      scale: baseScale
    });

    const half = coilGroupTransform(basePosition, baseScale, center, 0.5);
    expect(half.scale.x).toBe(0.5);
    expect(half.scale.y).toBe(0.5);
    expect(half.scale.z).toBe(1);
    // 新位置 + 新缩放 × 原局部中心 = 原包围盒中心
    expect(half.position.x + center.x * 0.5).toBeCloseTo(center.x, 6);
    expect(half.position.y + center.y * 0.5).toBeCloseTo(center.y, 6);
    expect(half.position.z).toBe(basePosition.z);
  });
});
