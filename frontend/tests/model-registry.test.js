import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import {
  A1_GEOMETRY,
  A1_MINI_GEOMETRY,
  MODEL_REGISTRY,
  P1_GEOMETRY,
  X1_GEOMETRY,
  normalizeModelName,
  resolveModelEntry
} from "../components/printer/twin/model-manifest";
import { printPose } from "../components/printer/twin/state-mapping";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

describe("T5-2 机型注册表", () => {
  it("内置 A1 / A1 mini / P1 / X1 四类机型", () => {
    expect(Object.keys(MODEL_REGISTRY)).toEqual(["a1mini", "a1", "p1", "x1"]);
    expect(MODEL_REGISTRY.a1.geometry).toBe(A1_GEOMETRY);
    expect(MODEL_REGISTRY.a1mini.geometry).toBe(A1_MINI_GEOMETRY);
    expect(MODEL_REGISTRY.p1.geometry).toBe(P1_GEOMETRY);
    expect(MODEL_REGISTRY.x1.geometry).toBe(X1_GEOMETRY);
  });

  it("normalizeModelName 去除大小写、空白、连接符与符号", () => {
    expect(normalizeModelName("  Bambu-Lab_A1 mini / Combo ")).toBe("bambulaba1minicombo");
    expect(normalizeModelName(null)).toBe("");
    expect(normalizeModelName(123)).toBe("");
  });

  it("printer.model 精确/包含匹配覆盖常见固件取值", () => {
    expect(resolveModelEntry("A1").id).toBe("a1");
    expect(resolveModelEntry("Bambu Lab A1").id).toBe("a1");
    expect(resolveModelEntry("A1 mini").id).toBe("a1mini");
    expect(resolveModelEntry("Bambu Lab A1 mini").id).toBe("a1mini");
    expect(resolveModelEntry("a1m").id).toBe("a1mini");
    expect(resolveModelEntry("P1P").id).toBe("p1");
    expect(resolveModelEntry("Bambu Lab P1S").id).toBe("p1");
    expect(resolveModelEntry("X1C").id).toBe("x1");
    expect(resolveModelEntry("X1 Carbon").id).toBe("x1");
    expect(resolveModelEntry("Bambu Lab X1E").id).toBe("x1");
  });

  it("A1 mini 不会被较短的 a1 规则抢先命中", () => {
    expect(resolveModelEntry("Bambu Lab A1 mini Combo").id).toBe("a1mini");
    expect(resolveModelEntry("A1-mini").id).toBe("a1mini");
  });

  it("未知/空/异常机型统一回退默认 A1", () => {
    for (const value of [null, undefined, "", "unknown", "Bambu Lab H2D", 42]) {
      expect(resolveModelEntry(value).id).toBe("a1");
    }
  });

  it("各机型几何自洽且 GLB 资源存在", () => {
    for (const entry of Object.values(MODEL_REGISTRY)) {
      const g = entry.geometry;
      expect(g.buildVolume).toBeGreaterThan(0);
      expect(g.bedCenter * 2).toBe(g.buildVolume);
      expect(g.bedTravelMM).toBe(g.buildVolume);
      expect(g.gantryTravelMM).toBe(g.buildVolume);
      expect(Math.abs(g.standbyPose.toolX)).toBeLessThanOrEqual(g.buildVolume / 2);
      expect(Math.abs(g.standbyPose.bedY)).toBeLessThanOrEqual(g.buildVolume / 2);
      expect(g.partFootprint.min).toBeLessThan(g.partFootprint.max);
      expect(g.partFootprint.max).toBeLessThanOrEqual(g.buildVolume);
      expect(entry.ams.position).toHaveLength(3);
      expect(entry.ams.scale).toBeGreaterThan(0);
      expect(existsSync(path.join(ROOT, "public", entry.glbPath.replace(/^\//, "")))).toBe(true);
    }
  });

  it("A1 mini 使用 180³ 构建体积，P1/X1 使用 256³", () => {
    expect(A1_MINI_GEOMETRY.buildVolume).toBe(180);
    expect(A1_MINI_GEOMETRY.bedCenter).toBe(90);
    expect(A1_MINI_GEOMETRY.printerHeightMM).toBe(365);
    expect(P1_GEOMETRY.buildVolume).toBe(256);
    expect(P1_GEOMETRY.printerHeightMM).toBe(457);
    expect(X1_GEOMETRY.buildVolume).toBe(256);
    expect(X1_GEOMETRY.printerHeightMM).toBe(457);
  });
});

describe("T5-2 多机型位姿映射", () => {
  const rows = [
    [10, 10, 40, 20, 50],
    [20, 20, 80, 10, 70]
  ];
  const twLayer = (overrides = {}) => ({
    layer: 2,
    phase: "running",
    running: true,
    clamped: 0.5,
    ...overrides
  });

  it("A1 mini 用自身 bedCenter 计算喷头与热床位置", () => {
    const pose = printPose(twLayer(), { layers: rows }, 0, {
      geometry: A1_MINI_GEOMETRY
    });
    expect(pose.layerZ).toBe(20);
    expect(pose.toolX).toBeCloseTo(20 - A1_MINI_GEOMETRY.bedCenter);
    expect(pose.bedY).toBeCloseTo(-(10 - A1_MINI_GEOMETRY.bedCenter));
    expect(pose.partH).toBe(20);
  });

  it("空闲/完成后回到对应机型的待机位", () => {
    const pose = printPose(
      twLayer({ phase: "finished", running: false }),
      { layers: rows },
      1,
      { geometry: P1_GEOMETRY }
    );
    expect(pose.toolX).toBe(P1_GEOMETRY.standbyPose.toolX);
    expect(pose.bedY).toBe(P1_GEOMETRY.standbyPose.bedY);
    expect(pose.layerZ).toBe(P1_GEOMETRY.standbyPose.layerZ);
  });

  it("无层索引的估算高度按当前机型构建体积缩放", () => {
    const pose = printPose(
      twLayer({ layer: null, clamped: 0.5 }),
      { layers: [] },
      0,
      { geometry: A1_MINI_GEOMETRY }
    );
    expect(pose.layerZ).toBeCloseTo(
      A1_MINI_GEOMETRY.idleLayerZ.min +
        0.5 * (A1_MINI_GEOMETRY.buildVolume - A1_MINI_GEOMETRY.idleLayerZ.margin)
    );
    expect(pose.partH).toBeCloseTo(0.5 * A1_MINI_GEOMETRY.partBlockHeight);
  });
});
