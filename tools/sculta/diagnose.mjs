/**
 * T5-4a/b: 使用 Sculta JS/WASM API 对全部内置 .pipe 资产做几何诊断。
 *
 * 实际调用的能力：
 * - session.inspect()            场景不变式（水密 / 非流形 / 退化面 / 包围盒）
 * - session.lint()               Layer A 工艺 lint + 装配接触图
 * - session.features(part)       平面 / 孔轴 / 对称性 / 对向壁厚采样
 * - query: clearance(a, b)       两两装配间隙（文本结果解析）
 * - query: section(part, z)      25% / 50% / 75% 高度截面（文本结果解析）
 *
 * 输出：frontend/generated/sculta-diagnostics.json（入库，供生产页展示与单测校验）。
 * 用法：cd tools/sculta && npm run diagnose
 */

import { mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { loadSculta } from "sculta-3d";

import {
  classifyClearance,
  classifyLint,
  classifyPartDiagnostics,
  parseClearanceOutput,
  parseSectionOutput,
  roundNumbers,
  summarizeDiagnostics
} from "./diagnose-lib.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCRIPTS_DIR = path.join(HERE, "scripts");
const PARTS_DIR = path.join(SCRIPTS_DIR, "parts");
const OUT_PATH = path.resolve(HERE, "../../frontend/generated/sculta-diagnostics.json");
const SECTION_RATIOS = [0.25, 0.5, 0.75];

function listPipe(dir) {
  return readdirSync(dir)
    .filter((name) => name.endsWith(".pipe"))
    .sort();
}

function pickInvariants(inv) {
  return {
    verts: inv.verts,
    faces: inv.faces,
    tris: inv.tris,
    watertight: inv.watertight,
    non_manifold_edges: inv.non_manifold_edges,
    boundary_edges: inv.boundary_edges,
    degenerate_faces: inv.degenerate_faces,
    nan_verts: inv.nan_verts,
    components: inv.components,
    volume: inv.volume,
    surface_area: inv.surface_area,
    bbox_min: inv.bbox_min,
    bbox_max: inv.bbox_max,
    size: inv.size
  };
}

function pickFeatures(result) {
  const features = result?.features ?? {};
  return {
    wall_thickness: features.wall_thickness ?? null,
    symmetry: features.symmetry ?? [false, false, false],
    plane_count: Array.isArray(features.planes) ? features.planes.length : 0,
    cylinder_count: Array.isArray(features.cylinders) ? features.cylinders.length : 0,
    cylinders: (features.cylinders ?? []).map((item) => ({
      kind: item.kind,
      axis_label: item.axis_label,
      diameter: item.diameter,
      height: item.height
    }))
  };
}

function pairsOf(names) {
  const pairs = [];
  for (let i = 0; i < names.length; i += 1) {
    for (let j = i + 1; j < names.length; j += 1) {
      pairs.push([names[i], names[j]]);
    }
  }
  return pairs;
}

function queryText(session, code, label) {
  const result = session.eval(code, { unit: "mm" });
  if (!result.ok) {
    throw new Error(`${label}: ${result.error ?? "Sculta 查询失败"}`);
  }
  return result.text ?? "";
}

function diagnoseScript(engine, { file, kind, sourceId }) {
  const source = readFileSync(file, "utf8");
  const session = engine.createSession();
  try {
    const evaluated = session.eval(source, { unit: "mm" });
    if (!evaluated.ok) {
      return {
        id: sourceId,
        kind,
        file: path.basename(file),
        ok: false,
        error: evaluated.error ?? "Sculta eval 失败",
        parts: [],
        clearance: [],
        lint: { clean: false, findings: [], contacts: [] },
        diagnostics: [
          { severity: "error", code: "SCULTA_EVAL_FAILED", part: null, message: evaluated.error ?? "eval 失败" }
        ]
      };
    }

    const inspected = session.inspect();
    const partNames = Object.keys(inspected.parts ?? {}).sort();
    const lint = session.lint();

    // 两两 clearance：覆盖接触与分离两类结果，明确使用 Sculta 查询能力。
    let clearance = [];
    const pairs = pairsOf(partNames);
    if (pairs.length > 0) {
      const query = pairs.map(([a, b]) => `clearance(${a}, ${b})`).join("\n");
      clearance = parseClearanceOutput(queryText(session, query, `${sourceId} clearance`));
    }

    const parts = [];
    for (const name of partNames) {
      const invariants = pickInvariants(inspected.parts[name] ?? {});
      let features = {
        wall_thickness: null,
        symmetry: [false, false, false],
        plane_count: 0,
        cylinder_count: 0,
        cylinders: []
      };
      let featureError = null;
      try {
        features = pickFeatures(session.features(name));
      } catch (error) {
        featureError = error?.message ?? String(error);
      }

      const sections = [];
      const zMin = Number(invariants.bbox_min?.[2]);
      const zMax = Number(invariants.bbox_max?.[2]);
      if (Number.isFinite(zMin) && Number.isFinite(zMax) && zMax > zMin) {
        for (const ratio of SECTION_RATIOS) {
          const z = roundNumbers(zMin + (zMax - zMin) * ratio);
          const text = queryText(session, `section(${name}, ${z})`, `${sourceId} section ${name}@${z}`);
          sections.push(...parseSectionOutput(text));
        }
      }

      const diagnostics = classifyPartDiagnostics({
        kind,
        partName: name,
        invariants,
        features,
        sections
      });
      if (featureError) {
        diagnostics.push({
          severity: "info",
          code: "FEATURES_UNAVAILABLE",
          part: name,
          message: `Sculta features 调用失败：${featureError}`
        });
      }

      parts.push(
        roundNumbers({
          name,
          invariants,
          features,
          sections,
          diagnostics
        })
      );
    }

    const lintDiagnostics = classifyLint(lint);
    const clearanceDiagnostics = classifyClearance(clearance, lint.contacts ?? []);
    const diagnostics = [
      ...parts.flatMap((part) => part.diagnostics),
      ...lintDiagnostics,
      ...clearanceDiagnostics
    ];

    return roundNumbers({
      id: sourceId,
      kind,
      file: path.basename(file),
      ok: true,
      parts,
      lint: {
        clean: Boolean(lint.clean),
        findings: lint.findings ?? [],
        contacts: lint.contacts ?? []
      },
      clearance,
      diagnostics
    });
  } catch (error) {
    return {
      id: sourceId,
      kind,
      file: path.basename(file),
      ok: false,
      error: error?.message ?? String(error),
      parts: [],
      clearance: [],
      lint: { clean: false, findings: [], contacts: [] },
      diagnostics: [
        {
          severity: "error",
          code: "SCULTA_DIAGNOSE_FAILED",
          part: null,
          message: error?.message ?? String(error)
        }
      ]
    };
  } finally {
    session.free();
  }
}

const engine = await loadSculta();
const sources = [
  ...listPipe(SCRIPTS_DIR).map((file) => ({
    file: path.join(SCRIPTS_DIR, file),
    kind: "twin",
    sourceId: `scripts/${file}`
  })),
  ...listPipe(PARTS_DIR).map((file) => ({
    file: path.join(PARTS_DIR, file),
    kind: "printable",
    sourceId: `scripts/parts/${file}`
  }))
];

const scripts = sources.map((item) => diagnoseScript(engine, item));
const allDiagnostics = scripts.flatMap((item) => item.diagnostics ?? []);
const allParts = scripts.flatMap((item) => item.parts ?? []);
const printableWalls = allParts
  .filter((part) => scripts.find((script) => script.parts.includes(part))?.kind === "printable")
  .map((part) => part.features?.wall_thickness?.min)
  .filter((value) => Number.isFinite(value));

const report = roundNumbers({
  schema_version: 1,
  tool: {
    name: "sculta-3d",
    version: "0.4.7",
    license: "GPL-3.0-or-later",
    runtime_dependency: false
  },
  generation: {
    command: "cd tools/sculta && npm run diagnose",
    source_root: "tools/sculta/scripts",
    section_ratios: SECTION_RATIOS
  },
  capabilities: {
    used: ["inspect", "lint", "features", "clearance", "section"],
    boundaries: [
      "仅构建期诊断；sculta-3d 不进入前端/后端运行时依赖",
      "不执行切片、不生成打印参数、不做实时运动仿真或动画",
      "wall_thickness 是 Sculta 的确定性对向壁厚采样，不等同于任意局部最薄点",
      "直接 clearance() 对共面贴合可能报 INTERSECTING；诊断以 lint 的 FlushContact 接触图消歧",
      "报告仅覆盖仓库内置 .pipe 资产，不分析用户上传的任意 3MF"
    ]
  },
  summary: {
    scripts: scripts.length,
    parts: allParts.length,
    watertight_parts: allParts.filter((part) => part.invariants?.watertight).length,
    printable_min_wall_mm: printableWalls.length > 0 ? Math.min(...printableWalls) : null,
    diagnostics: summarizeDiagnostics(allDiagnostics)
  },
  scripts
});

mkdirSync(path.dirname(OUT_PATH), { recursive: true });
writeFileSync(OUT_PATH, `${JSON.stringify(report, null, 2)}\n`, "utf8");

const summary = report.summary;
console.log(
  `Sculta 诊断完成：${summary.scripts} 个脚本 / ${summary.parts} 个零件 / ` +
    `水密 ${summary.watertight_parts} / 错误 ${summary.diagnostics.error} / ` +
    `警告 ${summary.diagnostics.warn} → ${path.relative(process.cwd(), OUT_PATH)}`
);
if (summary.diagnostics.error > 0) process.exit(1);
