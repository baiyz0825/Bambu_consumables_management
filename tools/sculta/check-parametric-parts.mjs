/**
 * T7-3：校验后端参数化生成模板（backend/app/resources/sculta_parts.json）。
 *
 * 对每个内置件分别以默认值、全最小、全最大运行真实 Sculta CLI：
 *   eval --strict --scene --out <tmp.stl> -
 * 然后校验导出的二进制 STL 结构、三角数、有限坐标与落床。
 *
 * 该脚本不依赖 Python，供本地与 CI 的 sculta job 在安装工具链后执行，保证
 * 模板与参数上下限在真实建模内核下始终可用。
 */

import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCULTA_BIN = path.join(HERE, "node_modules", ".bin", "sculta");
const DEFINITIONS_PATH = path.resolve(
  HERE,
  "../../backend/app/resources/sculta_parts.json"
);
const MAX_STL_BYTES = 5 * 1024 * 1024;

if (!existsSync(SCULTA_BIN)) {
  console.error("CHECK FAILED: 未找到 sculta CLI，请先在 tools/sculta 下执行 npm ci");
  process.exit(1);
}

const definitions = JSON.parse(readFileSync(DEFINITIONS_PATH, "utf8"));

function formatNumber(value, param) {
  const n = Number(value);
  if (!Number.isFinite(n)) throw new Error(`${param.key} 不是有限数值`);
  if (param.type === "int") {
    if (!Number.isInteger(n)) throw new Error(`${param.key} 必须为整数`);
    return String(n);
  }
  return String(Number(n.toFixed(4)));
}

function renderScript(part, values) {
  const params = new Map(part.params.map((param) => [param.key, param]));
  return part.template.replace(/\{\{([a-zA-Z_][a-zA-Z0-9_]*)\}\}/g, (_, key) => {
    const param = params.get(key);
    if (!param) throw new Error(`${part.id}: 模板引用了未登记参数 ${key}`);
    return formatNumber(values[key], param);
  });
}

function validateStl(buffer, label) {
  if (buffer.length < 84) throw new Error(`${label}: STL 小于 84 字节`);
  if (buffer.length > MAX_STL_BYTES) {
    throw new Error(`${label}: STL 超过 ${MAX_STL_BYTES} 字节上限`);
  }
  const header = buffer.toString("ascii", 0, 6);
  if (header !== "sculta") throw new Error(`${label}: STL 头不是 sculta（${header}）`);
  const triangles = buffer.readUInt32LE(80);
  if (triangles <= 0) throw new Error(`${label}: 三角数为 0`);
  if (buffer.length !== 84 + 50 * triangles) {
    throw new Error(`${label}: STL 长度与三角数不一致`);
  }
  let zMin = Infinity;
  for (let triangle = 0; triangle < triangles; triangle += 1) {
    const offset = 84 + triangle * 50;
    for (let i = 0; i < 12; i += 1) {
      const value = buffer.readFloatLE(offset + i * 4);
      if (!Number.isFinite(value)) throw new Error(`${label}: 含非有限浮点值`);
    }
    for (const index of [5, 8, 11]) {
      zMin = Math.min(zMin, buffer.readFloatLE(offset + index * 4));
    }
  }
  if (zMin < -0.01) throw new Error(`${label}: 网格低于床面 z=${zMin.toFixed(3)}`);
  return { triangles, size: buffer.length, zMin };
}

const workDir = mkdtempSync(path.join(tmpdir(), "sculta-parametric-"));
let failures = 0;
let checked = 0;

try {
  for (const part of definitions.parts) {
    const defaults = Object.fromEntries(part.params.map((p) => [p.key, p.default]));
    const minimums = Object.fromEntries(part.params.map((p) => [p.key, p.min]));
    const maximums = Object.fromEntries(part.params.map((p) => [p.key, p.max]));
    const cases = [
      ["default", defaults],
      ["min", minimums],
      ["max", maximums]
    ];
    for (const [caseName, values] of cases) {
      const label = `${part.id}/${caseName}`;
      const script = renderScript(part, values);
      const outPath = path.join(workDir, `${part.id}-${caseName}.stl`);
      const result = spawnSync(
        SCULTA_BIN,
        ["eval", "--strict", "--scene", "--out", outPath, "-"],
        { input: script, encoding: "utf8" }
      );
      if (result.error) {
        console.error(`✗ ${label}: 无法执行 CLI（${result.error.message}）`);
        failures += 1;
        continue;
      }
      if (result.status !== 0) {
        console.error(`✗ ${label}: CLI 退出码 ${result.status}`);
        console.error((result.stderr || result.stdout || "").trim());
        failures += 1;
        continue;
      }
      if (!existsSync(outPath)) {
        console.error(`✗ ${label}: CLI 未生成 STL`);
        failures += 1;
        continue;
      }
      try {
        const info = validateStl(readFileSync(outPath), label);
        console.log(
          `✓ ${label}: ${info.triangles} tris, ${(info.size / 1024).toFixed(1)} KB, zMin=${info.zMin.toFixed(3)}`
        );
        checked += 1;
      } catch (error) {
        console.error(`✗ ${error.message}`);
        failures += 1;
      }
    }
  }
} finally {
  rmSync(workDir, { recursive: true, force: true });
}

if (failures > 0) {
  console.error(`PARAMETRIC PART CHECK FAILED: ${failures} 项失败（通过 ${checked} 项）`);
  process.exit(1);
}

console.log(`PARAMETRIC PART CHECK OK: ${checked} 项全部通过`);
