/**
 * T5-4: Sculta 几何诊断报告的纯函数视图层。
 *
 * 报告由 `tools/sculta/diagnose.mjs` 构建期生成（frontend/generated/*.json）。
 * 这里只做防御性归一、统计和格式转换，便于生产页消费与 Vitest 测试。
 */

export const DIAGNOSTIC_SEVERITY_LABEL = {
  error: "错误",
  warn: "警告",
  info: "提示"
};

export const DIAGNOSTIC_KIND_LABEL = {
  twin: "工程模型",
  printable: "可打印件"
};

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function finiteNumber(value) {
  if (value === null || value === undefined || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export function countBySeverity(diagnostics) {
  const counts = { error: 0, warn: 0, info: 0 };
  for (const item of asArray(diagnostics)) {
    if (item?.severity in counts) counts[item.severity] += 1;
  }
  return counts;
}

export function formatWallMM(value) {
  const number = finiteNumber(value);
  return number === null ? "未采样" : `${number.toFixed(2)} mm`;
}

export function formatWallSummary(part) {
  const wall = part?.features?.wall_thickness;
  const minimum = finiteNumber(wall?.min);
  if (minimum === null) return "壁厚未采样";
  const median = finiteNumber(wall?.median);
  return `最薄 ${formatWallMM(minimum)}${median === null ? "" : ` · 中位 ${formatWallMM(median)}`}`;
}

export function formatSectionSummary(part) {
  const sections = asArray(part?.sections);
  if (sections.length === 0) return "无截面数据";
  const loops = sections.map((item) => finiteNumber(item.loops)).filter((value) => value !== null);
  const areas = sections.map((item) => finiteNumber(item.area)).filter((value) => value !== null);
  const loopText =
    loops.length > 0 ? Math.min(...loops) === Math.max(...loops) ? `${loops[0]}` : `${Math.min(...loops)}–${Math.max(...loops)}` : "—";
  const areaText =
    areas.length > 0
      ? Math.min(...areas) === Math.max(...areas)
        ? Number(areas[0]).toFixed(2)
        : `${Math.min(...areas).toFixed(2)}–${Math.max(...areas).toFixed(2)}`
      : "—";
  return `${sections.length} 截面 · 回环 ${loopText} · 面积 ${areaText} mm²`;
}

/**
 * 汇总报告。缺失字段按 0/空处理，不抛出，保证旧报告或手工编辑不会让
 * 生产页白屏。
 */
export function summarizeScultaDiagnostics(report) {
  const scripts = asArray(report?.scripts);
  const parts = scripts.flatMap((script) => asArray(script?.parts));
  const diagnostics = scripts.flatMap((script) => asArray(script?.diagnostics));
  const printableParts = scripts
    .filter((script) => script?.kind === "printable")
    .flatMap((script) => asArray(script?.parts));
  const wallValues = printableParts
    .map((part) => finiteNumber(part?.features?.wall_thickness?.min))
    .filter((value) => value !== null);

  return {
    scripts: scripts.length,
    parts: parts.length,
    printableScripts: scripts.filter((script) => script?.kind === "printable").length,
    watertightParts: parts.filter((part) => part?.invariants?.watertight === true).length,
    minPrintableWallMM: wallValues.length > 0 ? Math.min(...wallValues) : null,
    diagnostics: countBySeverity(diagnostics)
  };
}

/**
 * 报告脚本 → 页面行。字段都为可渲染的安全值。
 */
export function buildScultaDiagnosticRows(report) {
  return asArray(report?.scripts).map((script) => {
    const parts = asArray(script?.parts);
    const diagnostics = asArray(script?.diagnostics);
    const counts = countBySeverity(diagnostics);
    const wallValues = parts
      .map((part) => finiteNumber(part?.features?.wall_thickness?.min))
      .filter((value) => value !== null);
    const clearance = asArray(script?.clearance);
    return {
      id: String(script?.id ?? ""),
      file: String(script?.file ?? script?.id ?? "未命名"),
      kind: script?.kind === "printable" ? "printable" : "twin",
      ok: script?.ok !== false,
      error: script?.error ?? null,
      partNames: parts.map((part) => String(part?.name ?? "")).filter(Boolean),
      watertight: parts.length > 0 && parts.every((part) => part?.invariants?.watertight === true),
      minWallMM: wallValues.length > 0 ? Math.min(...wallValues) : null,
      wallSummary:
        wallValues.length > 0
          ? `最薄 ${formatWallMM(Math.min(...wallValues))}`
          : "壁厚未采样",
      sectionSummary:
        parts.length === 1 ? formatSectionSummary(parts[0]) : `${parts.length} 个零件 · 每件 3 截面`,
      contactCount: asArray(script?.lint?.contacts).length,
      clearanceCount: clearance.length,
      clearanceIntersections: clearance.filter((item) =>
        String(item?.kind ?? "").includes("INTERSECT")
      ).length,
      diagnostics,
      counts
    };
  });
}
