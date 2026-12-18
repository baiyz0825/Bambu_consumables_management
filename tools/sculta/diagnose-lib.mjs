/**
 * T5-4: Sculta 几何诊断的纯函数层。
 *
 * 与 WASM/CLI 隔离，便于 Vitest 直接验证文本解析、严重度规则与汇总逻辑。
 * 真正的 Sculta 调用在 `diagnose.mjs`。
 */

/** 可打印件的单墙下限（0.4mm 喷嘴的一条挤出线宽）。 */
export const MIN_PRINTABLE_WALL_MM = 0.42;

/** 数值统一四舍五入，避免浮点尾差让报告漂移。 */
export function roundNumber(value, digits = 3) {
  if (typeof value !== "number" || !Number.isFinite(value)) return value;
  const factor = 10 ** digits;
  return Math.round((value + Number.EPSILON) * factor) / factor;
}

export function roundNumbers(value, digits = 3) {
  if (typeof value === "number") return roundNumber(value, digits);
  if (Array.isArray(value)) return value.map((entry) => roundNumbers(entry, digits));
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, entry]) => [key, roundNumbers(entry, digits)])
    );
  }
  return value;
}

function parseNumberList(raw) {
  if (typeof raw !== "string") return [];
  return raw
    .split(",")
    .map((part) => Number(part.trim()))
    .filter((value) => Number.isFinite(value))
    .map((value) => roundNumber(value));
}

/**
 * 解析 `sculta eval` 的 clearance 查询行。
 * 兼容：`CLEAR min_dist=5.0 ...` 与 `CONTACT (min_dist=0.0, ...)`。
 */
export function parseClearanceOutput(text) {
  const output = [];
  for (const rawLine of String(text ?? "").split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line.startsWith("query: clearance(")) continue;
    const head = line.match(/^query: clearance\(([^,]+),\s*([^)]+)\):\s*([A-Za-z_]+)/);
    if (!head) continue;
    const distance = line.match(/min_dist=([-+0-9.eE]+)/);
    output.push({
      a: head[1].trim(),
      b: head[2].trim(),
      kind: head[3].trim().toUpperCase(),
      min_distance: distance ? roundNumber(Number(distance[1])) : null
    });
  }
  return output;
}

/**
 * 解析 `sculta eval` 的 section 查询行：
 * `query: section(part, z=1.000): loops=1 area=10.0000 perim=12.0000 xy=[...]..[...] size=[...]`
 */
export function parseSectionOutput(text) {
  const output = [];
  for (const rawLine of String(text ?? "").split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line.startsWith("query: section(")) continue;
    const head = line.match(
      /^query: section\(([^,]+),\s*z=([-+0-9.eE]+)\):\s*loops=(\d+)\s+area=([-+0-9.eE]+)\s+perim=([-+0-9.eE]+)/
    );
    if (!head) continue;
    const xy = line.match(/xy=\[([^\]]+)\]\.\.\[([^\]]+)\]/);
    const size = line.match(/\bsize=\[([^\]]+)\]/);
    output.push({
      part: head[1].trim(),
      z: roundNumber(Number(head[2])),
      loops: Number(head[3]),
      area: roundNumber(Number(head[4])),
      perimeter: roundNumber(Number(head[5])),
      xy_min: xy ? parseNumberList(xy[1]) : [],
      xy_max: xy ? parseNumberList(xy[2]) : [],
      size: size ? parseNumberList(size[1]) : []
    });
  }
  return output;
}

function diagnostic(severity, code, message, part = null) {
  return { severity, code, part, message };
}

/**
 * 单个零件的确定性诊断：水密/拓扑、可打印件壁厚、截面可用性。
 * lint 与 clearance 的装配级诊断由 `classifyLint` / `classifyClearance` 处理。
 */
export function classifyPartDiagnostics({
  kind,
  partName,
  invariants,
  features,
  sections,
  minWallMM = MIN_PRINTABLE_WALL_MM
}) {
  const diagnostics = [];
  const inv = invariants ?? {};

  if (inv.watertight !== true) {
    diagnostics.push(diagnostic("error", "NOT_WATERTIGHT", "网格不是水密流形", partName));
  }
  if (Number(inv.non_manifold_edges) > 0) {
    diagnostics.push(
      diagnostic("error", "NON_MANIFOLD_EDGES", `存在 ${inv.non_manifold_edges} 条非流形边`, partName)
    );
  }
  if (Number(inv.boundary_edges) > 0) {
    diagnostics.push(
      diagnostic("error", "BOUNDARY_EDGES", `存在 ${inv.boundary_edges} 条开放边界`, partName)
    );
  }
  if (Number(inv.degenerate_faces) > 0) {
    diagnostics.push(
      diagnostic("error", "DEGENERATE_FACES", `存在 ${inv.degenerate_faces} 个退化面`, partName)
    );
  }
  if (Number(inv.nan_verts) > 0) {
    diagnostics.push(
      diagnostic("error", "NAN_VERTICES", `存在 ${inv.nan_verts} 个非有限坐标顶点`, partName)
    );
  }

  if (kind === "printable") {
    const wall = features?.wall_thickness;
    if (!wall || !Number.isFinite(wall.min)) {
      diagnostics.push(
        diagnostic("info", "WALL_THICKNESS_UNAVAILABLE", "Sculta 未能采样到对向壁厚", partName)
      );
    } else if (wall.min < minWallMM) {
      diagnostics.push(
        diagnostic(
          "warn",
          "THIN_WALL",
          `最薄对向壁厚 ${roundNumber(wall.min)}mm < 单墙阈值 ${minWallMM}mm`,
          partName
        )
      );
    }
  }

  if (Array.isArray(sections) && sections.length > 0 && sections.every((s) => Number(s.loops) === 0)) {
    diagnostics.push(
      diagnostic("warn", "EMPTY_SECTIONS", "所有采样高度截面均为空，请检查模型坐标或朝向", partName)
    );
  }

  return diagnostics;
}

/** lint findings → 统一诊断项（warn/info，不改变 Sculta 原始严重度语义）。 */
export function classifyLint(lint) {
  const diagnostics = [];
  const report = lint ?? {};
  for (const finding of report.findings ?? []) {
    diagnostics.push(
      diagnostic(
        finding.severity === "warn" ? "warn" : "info",
        `LINT_${String(finding.code ?? "FINDING").toUpperCase()}`,
        String(finding.message ?? ""),
        finding.part ?? null
      )
    );
  }
  if (report.clean === false && diagnostics.length === 0) {
    diagnostics.push(diagnostic("warn", "LINT_NOT_CLEAN", "Sculta lint 未通过但未提供 findings"));
  }
  return diagnostics;
}

function pairKey(a, b) {
  return [String(a ?? ""), String(b ?? "")].sort().join("|");
}

/**
 * 装配间隙诊断：相交是错误，普通接触/分离为正常信息。
 *
 * Sculta 0.4.7 的直接 `clearance()` 对「共面贴合」有时返回
 * `INTERSECTING(min_dist=0)`，而同一场景的 `lint()` 接触图会准确给出
 * `FlushContact`。因此以 lint 接触图消歧：明确 FlushContact 的配对不报错，
 * 其余 intersecting 才记错误；原始 clearance 数组仍完整保留在报告中。
 */
export function classifyClearance(clearance, lintContacts = []) {
  const diagnostics = [];
  const contactKinds = new Map(
    (lintContacts ?? []).map((item) => [
      pairKey(item.a, item.b),
      String(item.kind ?? "").toLowerCase()
    ])
  );
  for (const item of clearance ?? []) {
    if (String(item.kind ?? "").includes("INTERSECT")) {
      if (contactKinds.get(pairKey(item.a, item.b)) === "flushcontact") continue;
      diagnostics.push(
        diagnostic(
          "error",
          "ASSEMBLY_INTERSECTING",
          `${item.a} 与 ${item.b} 体积相交（min_dist=${item.min_distance ?? "?"}mm）`
        )
      );
    }
  }
  return diagnostics;
}

export function summarizeDiagnostics(diagnostics) {
  const counts = { error: 0, warn: 0, info: 0 };
  for (const item of diagnostics ?? []) {
    if (item?.severity in counts) counts[item.severity] += 1;
  }
  return counts;
}
