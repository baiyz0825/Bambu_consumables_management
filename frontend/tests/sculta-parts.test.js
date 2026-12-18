/**
 * T5-3: 校准/实用件管线与 STL 产物校验。
 *
 * 纯 Node 断言（不依赖 three.js / jsdom）：
 * - parts 清单（lib/parts-catalog.js）与 frontend/public/parts/ 下 STL
 *   产物一一对应（清单文件都存在、目录文件都已登记）；
 * - 每个 STL 是合法二进制 STL：80 字节头（sculta 导出）+ uint32 三角数
 *   + 50B/三角，长度一致、三角数 > 0、顶点有限、网格落在床面（z >= 0）；
 * - 清单与 tools/sculta/parts-README.md 参数手册条目一致（id + 文件名出现）；
 * - 体积上限：单文件 < 2MB、合计 < 10MB；
 * - 下载文件名生成纯函数（downloadFileName / variantFileName）。
 *
 * 产物由 tools/sculta/build.mjs 生成（lint + sculta eval --out xxx.stl + 自检），
 * 生成后入库提交，测试在全新 checkout 上直接可跑。
 */

import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import { PARTS_CATALOG, downloadFileName, variantFileName } from "../lib/parts-catalog";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const PARTS_DIR = path.join(ROOT, "public", "parts");
const TOOLS_DIR = path.resolve(ROOT, "..", "tools", "sculta");

const MAX_SINGLE_BYTES = 2 * 1024 * 1024;
const MAX_TOTAL_BYTES = 10 * 1024 * 1024;

/** 清单里登记的全部 STL 文件名（去重）。 */
function catalogFiles() {
  const set = new Set();
  for (const part of PARTS_CATALOG) {
    for (const variant of part.variants) {
      set.add(variant.file);
    }
  }
  return set;
}

/** 解析二进制 STL：结构断言后返回 { tris, size, zMin }。 */
function parseStl(filePath) {
  const buf = readFileSync(filePath);
  expect(buf.length, "文件至少 84 字节（80 头 + uint32 数 + ≥1 三角）").toBeGreaterThanOrEqual(84);
  // sculta 0.4.7 写入的 STL 头以 "sculta" 起始
  expect(buf.toString("ascii", 0, 6), `STL 头应为 sculta 导出（${path.basename(filePath)}）`).toBe("sculta");
  const tris = buf.readUInt32LE(80);
  expect(tris, `${path.basename(filePath)} 三角形数应为正`).toBeGreaterThan(0);
  // 长度一致：84 + 50 * tris
  expect(buf.length).toBe(84 + 50 * tris);
  // 顶点均为有限数，统计最低 z（打印朝向应落在床面）
  let zMin = Infinity;
  for (let t = 0; t < tris; t += 1) {
    const base = 84 + 50 * t + 12;
    for (let v = 0; v < 3; v += 1) {
      const x = buf.readFloatLE(base + 12 * v);
      const y = buf.readFloatLE(base + 12 * v + 4);
      const z = buf.readFloatLE(base + 12 * v + 8);
      expect(Number.isFinite(x) && Number.isFinite(y) && Number.isFinite(z), `三角形 ${t} 顶点应为有限数`).toBe(true);
      zMin = Math.min(zMin, z);
    }
  }
  return { tris, size: buf.length, zMin, buf };
}

describe("T5-3 parts 清单与 STL 产物", () => {
  it("目录存在且清单非空", () => {
    expect(existsSync(PARTS_DIR)).toBe(true);
    expect(PARTS_CATALOG.length).toBeGreaterThanOrEqual(5);
    expect(catalogFiles().size).toBeGreaterThanOrEqual(8);
  });

  it("清单中每个变体文件都有对应 STL 产物", () => {
    for (const file of catalogFiles()) {
      expect(existsSync(path.join(PARTS_DIR, file)), `缺少产物 ${file}`).toBe(true);
    }
  });

  it("public/parts/ 下每个 STL 都登记在清单（无孤儿产物）", () => {
    const onDisk = readdirSync(PARTS_DIR).filter((f) => f.endsWith(".stl"));
    const catalog = catalogFiles();
    for (const file of onDisk) {
      expect(catalog.has(file), `产物 ${file} 未登记到 lib/parts-catalog.js`).toBe(true);
    }
  });

  it("每个 STL 是结构一致、落在床面的二进制 STL", () => {
    for (const file of catalogFiles()) {
      const { tris, size, zMin } = parseStl(path.join(PARTS_DIR, file));
      expect(tris, `${file} 应有实心网格`).toBeGreaterThan(0);
      expect(size).toBe(84 + 50 * tris);
      // 打印朝向：网格最低点应在床面上（浮点容差 0.01mm）
      expect(zMin, `${file} 应落在床面`).toBeGreaterThanOrEqual(-0.01);
    }
  });

  it("校准件五件齐备（温度塔/流量/PA/VFA/首层）", () => {
    const ids = PARTS_CATALOG.filter((p) => p.category === "calibration").map((p) => p.id);
    for (const id of ["temp-tower", "flow-test", "pa-tower", "vfa-block", "first-layer"]) {
      expect(ids, `缺少校准件 ${id}`).toContain(id);
    }
  });

  it("温度塔提供 5 段 / 8 段两个预生成变体", () => {
    const tower = PARTS_CATALOG.find((p) => p.id === "temp-tower");
    expect(tower.variants.map((v) => v.file).sort()).toEqual(["temp-tower-5.stl", "temp-tower-8.stl"]);
  });

  it("产物体积：单文件 < 2MB、合计 < 10MB", () => {
    const files = [...catalogFiles()];
    let total = 0;
    for (const file of files) {
      const size = statSync(path.join(PARTS_DIR, file)).size;
      expect(size, `${file} 超单文件上限 2MB`).toBeLessThan(MAX_SINGLE_BYTES);
      total += size;
    }
    expect(total, "产物合计超上限 10MB").toBeLessThan(MAX_TOTAL_BYTES);
  });
});

describe("T5-3d 清单与参数手册一致（parts-README.md）", () => {
  const readme = readFileSync(path.join(TOOLS_DIR, "parts-README.md"), "utf8");

  it("手册存在且每件的 id 章节与变体文件名都出现", () => {
    for (const part of PARTS_CATALOG) {
      // 章节锚：温度塔 / 流量校准件等名称至少出现一次
      expect(readme, `手册缺少 ${part.name} 章节`).toContain(part.name);
      for (const variant of part.variants) {
        expect(readme, `手册缺少变体文件 ${variant.file}`).toContain(variant.file);
      }
    }
  });

  it("手册保留流程与预设联动说明（T5-3c/T5-3d 契约）", () => {
    expect(readme).toContain("Bambu Studio");
    expect(readme).toContain("/studio/presets?category=filament");
  });
});

describe("T5-3 下载文件名纯函数", () => {
  it("variantFileName 按件+变体解析文件名，未登记返回 null", () => {
    expect(variantFileName("temp-tower", "5seg")).toBe("temp-tower-5.stl");
    expect(variantFileName("temp-tower", "8seg")).toBe("temp-tower-8.stl");
    expect(variantFileName("pa-tower", "default")).toBe("pa-tower.stl");
    expect(variantFileName("temp-tower", "6seg")).toBeNull();
    expect(variantFileName("no-such-part", "default")).toBeNull();
    expect(variantFileName(null, "default")).toBeNull();
  });

  it("downloadFileName 取路径最后一节并保证 .stl 后缀", () => {
    expect(downloadFileName("temp-tower-5.stl")).toBe("temp-tower-5.stl");
    expect(downloadFileName("/parts/temp-tower-5.stl")).toBe("temp-tower-5.stl");
    expect(downloadFileName("first-layer")).toBe("first-layer.stl");
    expect(downloadFileName("  ")).toBe("parts-download.stl");
    expect(downloadFileName(null)).toBe("parts-download.stl");
    expect(downloadFileName(undefined)).toBe("parts-download.stl");
  });
});
