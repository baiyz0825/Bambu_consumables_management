/**
 * T5-1a: Sculta 资产构建脚本。
 *
 * 把 scripts/*.pipe 建模脚本编译成 GLB，输出到 frontend/public/models/：
 *   1. `sculta lint --scene --json <script>`  —— 水密/退化面 + 装配接触检查，
 *      退出码非 0 或 JSON `clean:false`（有 findings）→ 构建失败；
 *   2. `sculta eval --scene --out <glb> <script>` —— 导出全部命名部件；
 *   3. 自检导出的 GLB：魔数 / 版本 / 节点命名符合
 *      frontend/components/printer/twin/model-manifest.js 的 ANCHOR_CONTRACT 正则。
 *
 * 用法：
 *   node build.mjs          # lint + 导出 + 校验
 *   node build.mjs --check  # 只跑 lint 与（若产物存在）GLB 校验，不写产物
 *
 * 依赖：先 `npm install`（锁定 sculta-3d@0.4.7，见 package.json / package-lock.json）。
 */

import { spawnSync } from "node:child_process";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCULTA_BIN = path.join(HERE, "node_modules", ".bin", "sculta");
const SCRIPTS_DIR = path.join(HERE, "scripts");
const MODELS_DIR = path.resolve(HERE, "../../frontend/public/models");
const MANIFEST_PATH = path.resolve(
  HERE,
  "../../frontend/components/printer/twin/model-manifest.js"
);

/** 每个脚本必须覆盖的锚点（key = ANCHOR_CONTRACT 键，值可为数量下限或 true）。 */
const REQUIRED_ANCHORS = {
  "a1-sculta.pipe": { toolhead: true, gantry: true, bed: true, screen: true },
  "ams-lite-sculta.pipe": { ams: true }
};

const checkOnly = process.argv.includes("--check");

const { ANCHOR_CONTRACT, classifyAnchorName } = await import(
  pathToFileURL(MANIFEST_PATH)
);

function fail(msg) {
  console.error(`BUILD FAILED: ${msg}`);
  process.exit(1);
}

/** 解析 GLB：返回 { json, binaryLength }，魔数/版本不对直接抛错。 */
function parseGlb(filePath) {
  const buf = readFileSync(filePath);
  const magic = buf.toString("ascii", 0, 4);
  if (magic !== "glTF") throw new Error(`魔数不是 glTF（得到 ${magic}）`);
  const version = buf.readUInt32LE(4);
  if (version !== 2) throw new Error(`glTF 版本不是 2（得到 ${version}）`);
  const jsonLength = buf.readUInt32LE(12);
  const json = JSON.parse(buf.slice(20, 20 + jsonLength).toString("utf8"));
  const binHeaderAt = 20 + jsonLength;
  const binLength = binHeaderAt + 8 <= buf.length ? buf.readUInt32LE(binHeaderAt) : 0;
  return { json, size: buf.length, binaryLength: binLength };
}

/** 收集 GLB 节点名与层级（root children = 深度 0）。 */
function glbNodeTree(json) {
  const scene = json.scenes?.[json.scene ?? 0] ?? { nodes: [] };
  const names = [];
  const roots = [];
  const walk = (index, depth, parentName) => {
    const node = json.nodes?.[index] ?? {};
    const name = node.name ?? "";
    names.push({ name, depth, parentName, mesh: node.mesh != null });
    (node.children ?? []).forEach((child) => walk(child, depth + 1, name));
  };
  scene.nodes.forEach((index) => {
    roots.push(json.nodes?.[index]?.name ?? "");
    walk(index, 0, null);
  });
  return { names, roots };
}

function triangleCount(json, binaryLength) {
  let tris = 0;
  (json.meshes ?? []).forEach((mesh) =>
    (mesh.primitives ?? []).forEach((prim) => {
      const acc = json.accessors?.[prim.indices ?? -1];
      if (acc) tris += Math.floor(acc.count / 3);
    })
  );
  return tris;
}

function runSculta(args, label) {
  const result = spawnSync(SCULTA_BIN, args, { encoding: "utf8" });
  if (result.error) fail(`${label}: 无法执行 sculta CLI（${result.error.message}）`);
  return result;
}

if (!existsSync(SCULTA_BIN)) {
  fail("未找到 sculta CLI，请先在 tools/sculta 下执行 `npm install`");
}

const scripts = readdirSync(SCRIPTS_DIR).filter((f) => f.endsWith(".pipe"));
if (scripts.length === 0) fail("scripts/ 下没有 .pipe 脚本");

let anyFailure = false;

for (const script of scripts) {
  const scriptPath = path.join(SCRIPTS_DIR, script);
  const outPath = path.join(MODELS_DIR, script.replace(/\.pipe$/, ".glb"));

  // —— 1. lint（水密/退化/装配接触）——
  const lint = runSculta(["lint", "--scene", "--json", scriptPath], `lint ${script}`);
  if (lint.status !== 0) {
    console.error(`✗ ${script}: lint 退出码 ${lint.status}`);
    console.error((lint.stderr || lint.stdout || "").trim());
    anyFailure = true;
    continue;
  }
  let lintJson;
  try {
    lintJson = JSON.parse(lint.stdout.trim().split("\n").pop());
  } catch {
    fail(`lint ${script}: 输出不是合法 JSON`);
  }
  if (lintJson.error) {
    console.error(`✗ ${script}: lint 报错 —— ${lintJson.error}`);
    anyFailure = true;
    continue;
  }
  if (!lintJson.clean || (lintJson.findings ?? []).length > 0) {
    console.error(`✗ ${script}: lint 未通过`);
    (lintJson.findings ?? []).forEach((f) =>
      console.error(`  [${f.severity}|${f.code}] ${f.part}: ${f.message}`)
    );
    anyFailure = true;
    continue;
  }
  console.log(`✓ ${script}: lint 通过（水密/退化/接触无 findings）`);

  if (checkOnly) {
    // --check：产物已存在时顺带校验
    if (existsSync(outPath)) {
      try {
        verifyGlb(outPath, script);
      } catch (err) {
        console.error(`✗ ${script}: GLB 校验失败 —— ${err.message}`);
        anyFailure = true;
      }
    } else {
      console.log(`  (--check) ${path.basename(outPath)} 尚未生成，跳过 GLB 校验`);
    }
    continue;
  }

  // —— 2. 导出 GLB ——
  const ev = runSculta(["eval", "--scene", "--out", outPath, scriptPath], `eval ${script}`);
  if (ev.status !== 0) {
    console.error(`✗ ${script}: eval 退出码 ${ev.status}`);
    console.error((ev.stderr || ev.stdout || "").trim());
    anyFailure = true;
    continue;
  }

  // —— 3. GLB 校验 ——
  try {
    verifyGlb(outPath, script);
  } catch (err) {
    console.error(`✗ ${script}: GLB 校验失败 —— ${err.message}`);
    anyFailure = true;
  }
}

/** 校验 GLB：结构 + 节点命名锚点契约 + 三角形数。 */
function verifyGlb(outPath, script) {
  const name = path.basename(outPath);
  const { json, size } = parseGlb(outPath);
  if (!json.asset || json.asset.version !== "2.0") {
    throw new Error(`${name}: asset.version 不是 2.0`);
  }
  const tree = glbNodeTree(json);
  if (tree.names.length === 0) throw new Error(`${name}: 没有任何节点`);

  // 三角形必须为正（退化空模型拒绝）
  const tris = triangleCount(json);
  if (tris <= 0) throw new Error(`${name}: 三角形数为 0`);

  // 根级节点必须命中契约要求的锚点
  const required = REQUIRED_ANCHORS[script];
  if (!required) throw new Error(`${script}: build.mjs 未登记 REQUIRED_ANCHORS`);
  const rootAnchors = new Set(
    tree.roots.map((n) => classifyAnchorName(n)).filter(Boolean)
  );
  for (const anchor of Object.keys(required)) {
    if (!rootAnchors.has(anchor)) {
      throw new Error(`${name}: 根级节点缺少锚点 ${anchor}（根节点: ${tree.roots.join(", ")}）`);
    }
  }
  // 根级节点不应命中非预期锚点（命名串锚点说明命名错了）
  for (const rootName of tree.roots) {
    const key = classifyAnchorName(rootName);
    if (key && !required[key]) {
      throw new Error(`${name}: 根节点 "${rootName}" 意外命中锚点 ${key}`);
    }
  }
  // ams 脚本：必须有 coil_0..coil_3 四个子节点
  if (script === "ams-lite-sculta.pipe") {
    const amsRoot = tree.roots.find((n) => classifyAnchorName(n) === "ams");
    const childNames = tree.names
      .filter((n) => n.depth === 1 && n.parentName === amsRoot)
      .map((n) => n.name);
    for (let i = 0; i < 4; i += 1) {
      if (!childNames.some((n) => n === `coil_${i}`)) {
        throw new Error(`${name}: ams 下缺少 coil_${i}（现有: ${childNames.join(", ")}）`);
      }
    }
  }

  const kb = (size / 1024).toFixed(1);
  console.log(`  ✓ ${name}: ${kb} KB, ${tris} tris, 根节点 [${tree.roots.join(", ")}]`);
}

if (anyFailure) fail("存在未通过的脚本/产物，见上方 ✗ 条目");

console.log(
  checkOnly
    ? "CHECK OK：lint 与（已生成产物的）GLB 校验全部通过"
    : "BUILD OK：lint + 导出 + GLB 校验全部通过"
);
