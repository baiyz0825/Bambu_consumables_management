/**
 * T5-1: Sculta 资产管线与 GLB 产物校验。
 *
 * 纯 Node 断言（不依赖 three.js / jsdom）：
 * - 产物存在且为合法 GLB（魔数 glTF、glTF 2.0、二进制块长度一致）；
 * - 节点命名符合 model-manifest.js 的 ANCHOR_CONTRACT 正则（真契约直接 import）；
 * - a1-sculta.glb 覆盖 toolhead/gantry/bed/screen 锚点、无命名串锚；
 * - ams-lite-sculta.glb 有 ams 根节点 + coil_0..coil_3 四料卷位；
 * - 管线完整性：脚本/锁版本/构建脚本存在（可复现性契约）。
 *
 * 产物由 tools/sculta/build.mjs 生成（`cd tools/sculta && npm install && node build.mjs`），
 * 生成后入库提交，测试在全新 checkout 上直接可跑。
 */

import { readFileSync, existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import {
  ANCHOR_CONTRACT,
  ANCHOR_KEYS,
  A1_GEOMETRY,
  classifyAnchorName
} from "../components/printer/twin/model-manifest";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const MODELS_DIR = path.join(ROOT, "public", "models");
const TOOLS_DIR = path.resolve(ROOT, "..", "tools", "sculta");

/** 最小 GLB 解析：魔数/版本/JSON 块/二进制块长度。 */
function parseGlb(filePath) {
  const buf = readFileSync(filePath);
  expect(buf.toString("ascii", 0, 4)).toBe("glTF");
  expect(buf.readUInt32LE(4)).toBe(2);
  const jsonLength = buf.readUInt32LE(12);
  expect(jsonLength).toBeGreaterThan(0);
  const json = JSON.parse(buf.slice(20, 20 + jsonLength).toString("utf8"));
  // JSON 块之后应紧跟二进制块头（length + type）
  const binHeaderAt = 20 + jsonLength;
  if (binHeaderAt + 8 <= buf.length) {
    const binLength = buf.readUInt32LE(binHeaderAt);
    expect(buf.toString("ascii", binHeaderAt + 4, binHeaderAt + 8)).toBe("BIN\0");
    expect(binLength).toBe(buf.length - binHeaderAt - 8);
  }
  return { json, buf };
}

function glbNodes(json) {
  const scene = json.scenes?.[json.scene ?? 0] ?? { nodes: [] };
  const out = [];
  const walk = (index, depth, parent, rootName) => {
    const node = json.nodes?.[index] ?? {};
    const name = node.name ?? "";
    out.push({ name, depth, parent, rootName, hasMesh: node.mesh != null });
    (node.children ?? []).forEach((child) =>
      walk(child, depth + 1, name, depth === 0 ? name : rootName)
    );
  };
  scene.nodes.forEach((index) => walk(index, 0, null, null));
  return out;
}

function glbTriangles(json) {
  let tris = 0;
  (json.meshes ?? []).forEach((mesh) =>
    (mesh.primitives ?? []).forEach((prim) => {
      const acc = json.accessors?.[prim.indices ?? -1];
      if (acc) tris += Math.floor(acc.count / 3);
    })
  );
  return tris;
}

/** 汇总所有有网格节点的 POSITION 包围盒（Sculta 仅用 translation，无旋转/缩放）。 */
function glbBounds(json) {
  const min = [Infinity, Infinity, Infinity];
  const max = [-Infinity, -Infinity, -Infinity];
  for (const node of json.nodes ?? []) {
    if (node.mesh == null) continue;
    const t = node.translation ?? [0, 0, 0];
    for (const prim of json.meshes[node.mesh].primitives ?? []) {
      const acc = json.accessors[prim.attributes.POSITION];
      for (let axis = 0; axis < 3; axis += 1) {
        min[axis] = Math.min(min[axis], acc.min[axis] + t[axis]);
        max[axis] = Math.max(max[axis], acc.max[axis] + t[axis]);
      }
    }
  }
  return { min, max, size: max.map((value, axis) => value - min[axis]) };
}

describe("T5-1 Sculta 资产管线", () => {
  it("GLB 产物存在（a1-sculta / ams-lite-sculta）", () => {
    expect(existsSync(path.join(MODELS_DIR, "a1-sculta.glb"))).toBe(true);
    expect(existsSync(path.join(MODELS_DIR, "ams-lite-sculta.glb"))).toBe(true);
    expect(existsSync(path.join(MODELS_DIR, "a1-mini-sculta.glb"))).toBe(true);
    expect(existsSync(path.join(MODELS_DIR, "p1s-sculta.glb"))).toBe(true);
    expect(existsSync(path.join(MODELS_DIR, "x1c-sculta.glb"))).toBe(true);
  });

  it("两个 GLB 都是合法 glTF 2.0 且含有效网格数据", () => {
    for (const file of ["a1-sculta.glb", "ams-lite-sculta.glb"]) {
      const { json } = parseGlb(path.join(MODELS_DIR, file));
      expect(json.asset?.version).toBe("2.0");
      expect(json.meshes?.length ?? 0).toBeGreaterThan(0);
      expect(glbTriangles(json)).toBeGreaterThan(0);
    }
  });

  it("a1-sculta.glb 根节点覆盖 toolhead/gantry/bed/screen 四锚点，且无命名串锚", () => {
    const { json } = parseGlb(path.join(MODELS_DIR, "a1-sculta.glb"));
    const roots = glbNodes(json).filter((n) => n.depth === 0).map((n) => n.name);
    const anchors = new Set(roots.map((name) => classifyAnchorName(name)).filter(Boolean));
    for (const key of ["toolhead", "gantry", "bed", "screen"]) {
      expect(anchors.has(key), `缺少锚点 ${key}`).toBe(true);
    }
    // "body" 属于机身：不应命中任何锚点
    expect(roots).toContain("body");
    expect(classifyAnchorName("body")).toBeNull();
    // 每个锚点根节点整棵子树内（深度 ≤ 2，与 collectAnchorParts 的遍历窗口一致）
    // 必须有网格，twin 才有东西可驱动
    const all = glbNodes(json);
    for (const key of ["toolhead", "gantry", "bed", "screen"]) {
      expect(
        all.some(
          (n) => n.rootName !== null && classifyAnchorName(n.rootName) === key && n.hasMesh
        ),
        `锚点 ${key} 子树内应有网格`
      ).toBe(true);
    }
  });

  it("a1-sculta.glb 节点名逐个通过 ANCHOR_CONTRACT 正则归类", () => {
    const { json } = parseGlb(path.join(MODELS_DIR, "a1-sculta.glb"));
    for (const { name } of glbNodes(json)) {
      if (name === "body") {
        expect(classifyAnchorName(name)).toBeNull();
      } else {
        expect(classifyAnchorName(name), `节点 ${name} 应命中锚点`).not.toBeNull();
      }
    }
  });

  it("ams-lite-sculta.glb 有 ams 根节点 + frame + coil_0..coil_3 四料卷位", () => {
    const { json } = parseGlb(path.join(MODELS_DIR, "ams-lite-sculta.glb"));
    const nodes = glbNodes(json);
    const amsRoot = nodes.find((n) => n.depth === 0 && classifyAnchorName(n.name) === "ams");
    expect(amsRoot, "根级应有 ams 锚点节点").toBeTruthy();
    expect(amsRoot.name).toBe("ams");
    const children = nodes.filter((n) => n.depth === 1 && n.parent === "ams").map((n) => n.name);
    expect(children).toContain("frame");
    for (let i = 0; i < 4; i += 1) {
      expect(children).toContain(`coil_${i}`);
    }
    // 料卷节点名 "coil_N" 本身不命中 ams 正则——依赖父级 "ams" 的
    // 「命中即整棵子树归该锚点」规则（与 ams-lite-model.js 的 coilRefs 命名对齐）
    expect(classifyAnchorName("coil_0")).toBeNull();

    // T7-11：官方规格 397×208×342mm（GLB 为米、Y-up → X 宽 / Y 高 / Z 深）。
    const { size } = glbBounds(json);
    expect(size[0]).toBeCloseTo(0.397, 3);
    expect(size[1]).toBeCloseTo(0.342, 3);
    expect(size[2]).toBeCloseTo(0.208, 3);
    expect(glbTriangles(json)).toBeGreaterThan(20000);

    // frame 是单节点多材质网格，覆盖机身/支架/法兰/送料器/齿轮/按钮/PTFE。
    const frameMeshNodes = json.nodes.filter(
      (node) => node.name === "frame" && node.mesh != null
    );
    expect(frameMeshNodes).toHaveLength(1);
    const frameMesh = json.meshes[frameMeshNodes[0].mesh];
    expect(frameMesh.primitives.length).toBeGreaterThanOrEqual(12);
    const frameMaterials = new Set(
      frameMesh.primitives.map((prim) => json.materials[prim.material]?.name)
    );
    for (const name of [
      "ams_body",
      "ams_flange",
      "ams_holder",
      "ams_feeder",
      "ams_gear",
      "ams_release",
      "ams_stand",
      "ams_ptfe"
    ]) {
      expect(frameMaterials.has(name), `frame 缺少材质 ${name}`).toBe(true);
    }

    // 四个 coil 是独立节点，按左右 × 前后分布。
    for (let i = 0; i < 4; i += 1) {
      const meshNodes = json.nodes.filter(
        (node) => node.name === `coil_${i}` && node.mesh != null
      );
      expect(meshNodes, `coil_${i} 应有独立网格节点`).toHaveLength(1);
    }
  });

  it("a1 产物尺寸与 A1_GEOMETRY 构建体积同量级（256³ 床板）", () => {
    const { json, buf } = parseGlb(path.join(MODELS_DIR, "a1-sculta.glb"));
    // 找 bed 网格的 POSITION accessor，验证 x 跨度 ≈ 0.256（米，GLB 缩放到米）
    const bedNode = json.nodes.find((n) => n.name === "heatbed") ??
      json.nodes.find((n) => n.name === "bed");
    const leaf = json.nodes[bedNode.children[bedNode.children.length - 1]];
    const mesh = json.meshes[leaf.mesh];
    const posAcc = json.accessors[mesh.primitives[0].attributes.POSITION];
    // sculta 导出按米缩放：256mm 床板 → x 跨度 ~0.256
    expect(posAcc.max[0] - posAcc.min[0]).toBeGreaterThan(0.2);
    expect(posAcc.max[0] - posAcc.min[0]).toBeLessThan(0.3);
    expect(A1_GEOMETRY.buildVolume).toBe(256);
    expect(buf.length).toBeLessThan(2 * 1024 * 1024); // 单产物 <2MB 才入库
  });

  it("多机型变体 GLB 根节点锚点齐全，床板尺寸匹配对应构建体积", () => {
    const variants = [
      ["a1-mini-sculta.glb", 180],
      ["p1s-sculta.glb", 256],
      ["x1c-sculta.glb", 256]
    ];
    for (const [file, buildVolume] of variants) {
      const { json } = parseGlb(path.join(MODELS_DIR, file));
      const roots = glbNodes(json).filter((n) => n.depth === 0).map((n) => n.name);
      const anchors = new Set(roots.map((name) => classifyAnchorName(name)).filter(Boolean));
      for (const key of ["toolhead", "gantry", "bed", "screen"]) {
        expect(anchors.has(key), `${file} 缺少锚点 ${key}`).toBe(true);
      }
      expect(roots).toContain("body");

      let bedNode =
        json.nodes.find((n) => n.name === "heatbed") ??
        json.nodes.find((n) => n.name === "bed");
      while (bedNode && bedNode.mesh == null && bedNode.children?.length) {
        bedNode = json.nodes[bedNode.children[bedNode.children.length - 1]];
      }
      expect(bedNode?.mesh).not.toBeNull();
      const prim = json.meshes[bedNode.mesh].primitives[0];
      const pos = json.accessors[prim.attributes.POSITION];
      // Sculta 导出 GLB 时 mm → m，床板 x 跨度应等于构建体积。
      expect(pos.max[0] - pos.min[0]).toBeCloseTo(buildVolume / 1000, 2);
    }
  });

  it("管线可复现：脚本、构建器、版本锁定与文档齐备", () => {
    for (const file of [
      "build.mjs",
      "package.json",
      "package-lock.json",
      "README.md",
      "scripts/a1-sculta.pipe",
      "scripts/ams-lite-sculta.pipe",
      "scripts/a1-mini-sculta.pipe",
      "scripts/p1s-sculta.pipe",
      "scripts/x1c-sculta.pipe"
    ]) {
      expect(existsSync(path.join(TOOLS_DIR, file)), `tools/sculta/${file} 应存在`).toBe(true);
    }
    const pkg = JSON.parse(readFileSync(path.join(TOOLS_DIR, "package.json"), "utf8"));
    // 固定版本（无 ^/~ 前缀），保证构建可复现
    expect(pkg.devDependencies["sculta-3d"]).toBe("0.4.7");
  });
});

describe("锚点契约自检（model-manifest.js 纯断言）", () => {
  it("ANCHOR_CONTRACT 五键齐全且正则可安全复用（无 g 标志）", () => {
    expect(Object.keys(ANCHOR_CONTRACT)).toEqual(ANCHOR_KEYS);
    for (const key of ANCHOR_KEYS) {
      expect(ANCHOR_CONTRACT[key].glb).toBeInstanceOf(RegExp);
      expect(ANCHOR_CONTRACT[key].glb.global, `${key}.glb 不应带 g 标志`).toBe(false);
    }
  });

  it("示例命名归类正确", () => {
    expect(classifyAnchorName("toolhead_extruder")).toBe("toolhead");
    expect(classifyAnchorName("X_axis_carriage")).toBe("gantry");
    expect(classifyAnchorName("heatbed")).toBe("bed");
    expect(classifyAnchorName("ams_spool_2")).toBe("ams");
    expect(classifyAnchorName("touch_screen")).toBe("screen");
    expect(classifyAnchorName("frame_body")).toBeNull();
  });
});
