import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as THREE from "three";
import { GLTFLoader } from "three/examples/jsm/loaders/GLTFLoader.js";
import { describe, expect, it } from "vitest";

import {
  boundsOfObjects,
  glbMotionTargets,
  normalizeGlbRoot,
  printedClipConstant,
  printedObjectPlacement,
  resolveGlbBedAnchor,
  resolveGlbToolheadAnchor
} from "../components/printer/twin/glb-layout";
import {
  A1_GEOMETRY,
  classifyAnchorName,
  collectAnchorParts
} from "../components/printer/twin/model-manifest";
import { printBedY, printPose } from "../components/printer/twin/state-mapping";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const A1_GLB = path.join(ROOT, "public", "models", "a1.glb");

function parseGlb(filePath) {
  const buf = readFileSync(filePath);
  const jsonLength = buf.readUInt32LE(12);
  return JSON.parse(buf.subarray(20, 20 + jsonLength).toString("utf8"));
}

async function loadGlb(filePath) {
  const buf = readFileSync(filePath);
  const arrayBuffer = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
  return new Promise((resolve, reject) => {
    new GLTFLoader().parse(arrayBuffer, "", resolve, reject);
  });
}

describe("A1 GLB 锚点与真实渲染坐标", () => {
  it("资产节点名满足锚点契约（含独立 buildplate）", () => {
    const json = parseGlb(A1_GLB);
    const names = (json.nodes || []).map((node) => node.name || "");

    expect(names).toContain("Bambulab_A1_display");
    expect(names).toContain("Bambulab_A1_heatbed");
    expect(names).toContain("Bambulab_A1_buildplate");
    expect(names).toContain("Bambulab_A1_X_axis");
    expect(names).toContain("Bambulab_A1_Toolhead");

    expect(classifyAnchorName("Bambulab_A1_display")).toBe("screen");
    expect(classifyAnchorName("Bambulab_A1_heatbed")).toBe("bed");
    expect(classifyAnchorName("Bambulab_A1_buildplate")).toBe("bed");
    expect(classifyAnchorName("Bambulab_A1_X_axis")).toBe("gantry");
    expect(classifyAnchorName("Bambulab_A1_Toolhead")).toBe("toolhead");
    expect(classifyAnchorName("Bambulab_A1_frame")).toBeNull();
  });

  it("GLTFLoader 加载后能收集全部可动锚点并得到真实床面/喷头基准", async () => {
    const gltf = await loadGlb(A1_GLB);
    const root = gltf.scene.clone(true);
    const scale = normalizeGlbRoot(root, A1_GEOMETRY.printerHeightMM);

    const box = new THREE.Box3().setFromObject(root);
    const size = new THREE.Vector3();
    const center = new THREE.Vector3();
    box.getSize(size);
    box.getCenter(center);
    expect(size.y).toBeCloseTo(A1_GEOMETRY.printerHeightMM, 1);
    expect(box.min.y).toBeCloseTo(0, 2);
    expect(center.x).toBeCloseTo(0, 2);
    expect(center.z).toBeCloseTo(0, 2);

    const parts = collectAnchorParts(root);
    expect(parts.toolhead.map((node) => node.name)).toEqual(["Bambulab_A1_Toolhead"]);
    expect(parts.gantry.map((node) => node.name)).toEqual(["Bambulab_A1_X_axis"]);
    expect(parts.screen.map((node) => node.name)).toEqual(["Bambulab_A1_display"]);
    expect(parts.bed.map((node) => node.name).sort()).toEqual([
      "Bambulab_A1_buildplate",
      "Bambulab_A1_heatbed"
    ]);
    expect(parts.ams).toHaveLength(0);

    const bedAnchor = resolveGlbBedAnchor(parts, A1_GEOMETRY);
    expect(bedAnchor.x).toBeCloseTo(-10.5, 0);
    expect(bedAnchor.y).toBeCloseTo(84, 0);
    expect(bedAnchor.z).toBeCloseTo(97.7, 0);
    expect(bedAnchor.w).toBeGreaterThan(0);
    expect(bedAnchor.d).toBeGreaterThan(0);

    const toolheadAnchor = resolveGlbToolheadAnchor(parts);
    expect(toolheadAnchor).not.toBeNull();
    expect(toolheadAnchor.centerX).toBeCloseTo(-9.75, 0);
    expect(toolheadAnchor.tipY).toBeCloseTo(158, 0);
    expect(scale).toBeGreaterThan(900);
  });

  it("运动目标换算回世界空间后等于毫米位移，不会被 rootScale 放大", () => {
    const scale = 1002.33;
    const bedAnchor = { x: -10.5, y: 84, z: 97.7, w: 150, d: 150 };
    const toolheadAnchor = { centerX: -9.75, tipY: 158.1 };
    const pose = { layerZ: 40, toolX: 20, bedY: 25 };

    const motion = glbMotionTargets({
      pose,
      rootScale: scale,
      bedAnchor,
      toolheadAnchor
    });

    expect(Math.abs(motion.gantryY)).toBeLessThan(0.1);
    expect(motion.gantryY * scale).toBeCloseTo(bedAnchor.y + pose.layerZ - toolheadAnchor.tipY, 4);
    expect(motion.toolheadY * scale).toBeCloseTo(motion.gantryY * scale, 4);
    expect(motion.toolheadX * scale).toBeCloseTo(
      bedAnchor.x + pose.toolX - toolheadAnchor.centerX,
      4
    );
    expect(motion.bedZ * scale).toBeCloseTo(pose.bedY, 4);
  });

  it("实际 GLB 部件应用位姿后：喷嘴贴层高、龙门升降、喷头走 X、热床走 Y", async () => {
    const gltf = await loadGlb(A1_GLB);
    const root = gltf.scene.clone(true);
    const scale = normalizeGlbRoot(root, A1_GEOMETRY.printerHeightMM);
    const parts = collectAnchorParts(root);
    const bedAnchor = resolveGlbBedAnchor(parts, A1_GEOMETRY);
    const toolheadAnchor = resolveGlbToolheadAnchor(parts);
    expect(toolheadAnchor).not.toBeNull();

    const initial = new Map();
    Object.values(parts).forEach((list) =>
      list.forEach((obj) => {
        if (!initial.has(obj)) initial.set(obj, obj.position.clone());
      })
    );

    const applyPose = (pose) => {
      const motion = glbMotionTargets({
        pose,
        rootScale: scale,
        bedAnchor,
        toolheadAnchor
      });
      [...parts.gantry, ...parts.toolhead, ...parts.bed].forEach((obj) => {
        const base = initial.get(obj);
        obj.position.copy(base);
      });
      parts.gantry.forEach((obj) => {
        obj.position.y += motion.gantryY;
      });
      parts.toolhead.forEach((obj) => {
        obj.position.x += motion.toolheadX;
        obj.position.y += motion.toolheadY;
      });
      parts.bed.forEach((obj) => {
        obj.position.z += motion.bedZ;
      });
      root.updateMatrixWorld(true);
      return {
        gantry: boundsOfObjects(parts.gantry),
        toolhead: boundsOfObjects(parts.toolhead),
        bed: boundsOfObjects(parts.bed)
      };
    };

    const low = applyPose({ layerZ: 0.4, toolX: -20, bedY: 12 });
    expect(low.toolhead.min.y).toBeCloseTo(bedAnchor.y + 0.4, 1);

    const high = applyPose({ layerZ: 80, toolX: 40, bedY: -35 });
    expect(high.toolhead.min.y).toBeCloseTo(bedAnchor.y + 80, 1);
    expect(high.gantry.min.y - low.gantry.min.y).toBeCloseTo(79.6, 1);
    expect(high.toolhead.min.y - low.toolhead.min.y).toBeCloseTo(79.6, 1);

    const highToolCenter = new THREE.Vector3();
    high.toolhead.getCenter(highToolCenter);
    expect(highToolCenter.x).toBeCloseTo(bedAnchor.x + 40, 1);
    expect(high.bed.min.z - low.bed.min.z).toBeCloseTo(-47, 1);
    expect(high.bed.max.y).toBeCloseTo(low.bed.max.y, 6);
    expect(high.toolhead.max.y).toBeLessThan(A1_GEOMETRY.printerHeightMM);
  });

  it("真实打印件按 GLB 床面锚点放置并裁剪，无锚点时回退参数化原点", () => {
    const bedAnchor = { x: -10.5, y: 84, z: 97.7, w: 150, d: 150 };
    const placement = printedObjectPlacement(A1_GEOMETRY, bedAnchor);
    expect(placement.x).toBeCloseTo(bedAnchor.x - A1_GEOMETRY.bedCenter, 5);
    expect(placement.y).toBeCloseTo(bedAnchor.y, 5);
    expect(placement.z).toBeCloseTo(bedAnchor.z + A1_GEOMETRY.bedCenter, 5);
    expect(placement.clipBaseY).toBeCloseTo(bedAnchor.y, 5);
    expect(printedClipConstant(placement.clipBaseY, 10.2)).toBeCloseTo(bedAnchor.y + 10.2, 5);

    const fallback = printedObjectPlacement(A1_GEOMETRY, null);
    expect(fallback).toEqual({
      x: -A1_GEOMETRY.bedCenter,
      y: 0,
      z: A1_GEOMETRY.bedCenter,
      clipBaseY: 0
    });
    expect(printedClipConstant(fallback.clipBaseY, 10)).toBe(10);
    expect(printedClipConstant(fallback.clipBaseY, null)).toBe(1e6);
  });
});

describe("真实打印件与 GLB 热床同步位移", () => {
  const rows = [
    [10, 100, 156, 100, 156],
    [20, 100, 156, 90, 146]
  ];
  const baseTw = {
    layer: 2,
    phase: "running",
    running: true,
    clamped: 0.5
  };

  it("printBedY 与 printPose.bedY 在运行/暂停/完成/换盘分支一致", () => {
    const cases = [
      { tw: baseTw, plateChange: false },
      { tw: { ...baseTw, phase: "paused", running: false }, plateChange: false },
      { tw: { ...baseTw, phase: "finished", running: false }, plateChange: false },
      { tw: baseTw, plateChange: true }
    ];
    for (const { tw, plateChange } of cases) {
      const options = { geometry: A1_GEOMETRY, plateChange };
      expect(printBedY(tw, { layers: rows }, 1.25, options)).toBeCloseTo(
        printPose(tw, { layers: rows }, 1.25, options).bedY,
        8
      );
    }

    const idleOptions = { geometry: A1_GEOMETRY, plateChange: false };
    const idleTw = { layer: null, phase: "idle", running: false, clamped: 0 };
    expect(printBedY(idleTw, { layers: [] }, 0, idleOptions)).toBe(
      A1_GEOMETRY.standbyPose.bedY
    );
    expect(printBedY(idleTw, { layers: [] }, 0, { ...idleOptions, plateChange: true })).toBe(0);
  });
});
