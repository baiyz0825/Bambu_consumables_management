/**
 * 模型锚点契约与机型注册表（纯数据模块，不依赖 React / three.js）。
 *
 * 这是数字孪生「模型 ↔ 数据」契约的唯一事实来源（source of truth）：
 * - 机型注册表：`printer.model` → 模型条目（GLB 路径 + 参数化回退 + 几何常量）
 * - 锚点契约：`toolhead / gantry / bed / ams / screen` 五类部件
 *   - GLB 侧：节点名关键词匹配规则（`ANCHOR_CONTRACT[key].glb`）
 *   - 参数化侧：模型内部用同名锚点组织部件（ref / 材质 ref）
 * - 尺寸常量：构建体积、归一化高度、床坐标原点、待机位与层内扫描速率
 *
 * 接入新机型（如 T5-1 Sculta 资产管线）时：
 * 1. 在 `MODEL_REGISTRY` 增加条目（`id` 与 `aliases` 用于 `printer.model` 匹配）；
 * 2. 为条目提供独立 geometry（构建体积、行程、待机位、打印件范围）；
 * 3. 在 `twin-view.js` 的 `MODEL_IMPLEMENTATIONS` 绑定该机型的组件实现；
 * 4. GLB 节点命名遵守 `ANCHOR_CONTRACT`，由 `state-mapping` 按条目几何驱动。
 * 未知机型一律回退默认机型（`DEFAULT_MODEL_ID`）。
 */

/** 锚点（部件分类）键。GLB 归类与参数化模型共用这一组键。 */
export const ANCHOR_KEYS = ["toolhead", "gantry", "bed", "ams", "screen"];

/**
 * 锚点契约：
 * - `glb`：GLB 节点名（含装配组名）的不区分大小写匹配正则，命中则整棵子树归该锚点；
 * - `purpose`：该锚点被哪些数据联动驱动（人类可读文档）。
 * 参数化模型侧的对应关系见 `public/models/README.md` 的锚点表。
 */
export const ANCHOR_CONTRACT = {
  toolhead: {
    label: "喷头",
    glb: /toolhead|tool_head|extruder|hotend|hot_end|nozzle|print_?head|工具头|喷头/i,
    purpose: "随层高升降（Z）+ 沿横梁走 X；喷嘴温度 → emissive 变色"
  },
  gantry: {
    label: "龙门",
    glb: /gantry|x[\s_-]?axis|xaxis|beam|rail|carriage|龙门|横梁/i,
    purpose: "随层高升降（Z）"
  },
  bed: {
    label: "热床",
    glb: /heatbed|heat_?bed|build_?plate|bed_?plate|^bed\b|热床|床板/i,
    purpose: "热床前后移动（Y）；热床温度 → emissive 变色"
  },
  ams: {
    label: "AMS 料仓",
    glb: /ams|spool|filament|料盘/i,
    purpose: "料卷颜色 / 换料目标槽高亮 / HMS 模块 07 故障脉冲"
  },
  screen: {
    label: "屏幕",
    glb: /screen|display|touch|屏幕/i,
    purpose: "静态展示（暂无数据联动）"
  }
};

/**
 * 按节点名归类锚点。注意正则不带 g 标志，可安全复用（无 lastIndex 问题）。
 */
export function classifyAnchorName(name) {
  for (const key of ANCHOR_KEYS) {
    if (ANCHOR_CONTRACT[key].glb.test(name)) return key;
  }
  return null;
}

/**
 * GLB 加载器共用归类逻辑：从场景根节点浅层匹配（深度 ≤ 2），
 * 命中即整棵子树归该锚点，未命中的部件视为机身保持不动。
 * 返回 `{ [anchorKey]: Object3D[] }`。
 */
export function collectAnchorParts(root) {
  const buckets = { toolhead: [], gantry: [], bed: [], ams: [], screen: [] };

  const visit = (node, depth) => {
    if (!node || depth > 2) return;
    const name = [node.name, node.userData?.name].filter(Boolean).join(" ");
    const key = classifyAnchorName(name);
    if (key) {
      buckets[key].push(node);
      return;
    }
    node.children.forEach((child) => visit(child, depth + 1));
  };

  root.children.forEach((child) => visit(child, 0));
  return buckets;
}

/** AMS Lite GLB 的四个料卷位节点名（与 tools/sculta/scripts/ams-lite-sculta.pipe 对齐）。 */
export const AMS_LITE_COIL_COUNT = 4;
export const AMS_LITE_COIL_NAMES = Object.freeze(
  Array.from({ length: AMS_LITE_COIL_COUNT }, (_, index) => `coil_${index}`)
);

/** 精确解析 `coil_0..coil_3`，不依赖通用锚点正则。 */
export function parseAmsLiteCoilIndex(name) {
  const match = /^coil_([0-3])$/.exec(String(name ?? "").trim());
  return match ? Number(match[1]) : null;
}

/**
 * 从 AMS Lite 场景树中按节点名收集四个料卷位。
 *
 * 返回按槽位 0..3 排列的数组；缺失槽位为 null。遍历深度限制在 3 层内，
 * 足以覆盖 `ams → coil_i → mesh`，同时与根锚点整棵子树归类保持一致。
 */
export function collectAmsLiteCoilGroups(root) {
  const out = Array(AMS_LITE_COIL_COUNT).fill(null);
  const visit = (node, depth) => {
    if (!node || depth > 3) return;
    const index = parseAmsLiteCoilIndex(node.name);
    if (index !== null && !out[index]) out[index] = node;
    const children = Array.isArray(node.children) ? node.children : [];
    children.forEach((child) => visit(child, depth + 1));
  };
  visit(root, 0);
  return out;
}

/**
 * A1 几何/驱动常量（单位 mm，坐标系与参数化模型一致：
 * three.x = 打印 X，three.y = 打印 Z 高度，three.z = -打印 Y）。
 * 尺寸来源：A1 公开规格 —— 打印体积 256³，整机高 430。
 */
export const A1_GEOMETRY = {
  /** 整机外形宽/深（公开规格，用于参数化回退与场景构图） */
  bodyWidthMM: 420,
  bodyDepthMM: 380,
  /** 构建体积边长 256³ */
  buildVolume: 256,
  /** GLB 归一化目标整机高度 */
  printerHeightMM: 430,
  /** Bambu 床坐标原点在床角（0..256），模型以床中心为原点 */
  bedCenter: 128,
  /** 热床 / 龙门行程（由构建体积推出） */
  bedTravelMM: 256,
  gantryTravelMM: 256,
  /**
   * 待机位（T3-3）：空闲 / 完成 / 失败时喷头停横梁左端、热床退到前侧、
   * 龙门降到低位静止。A1 固件不回传坐标，此为约定俗成的示意停靠位。
   */
  standbyPose: { toolX: -96, bedY: 90, layerZ: 40 },
  /** 换盘示意位（T3-4 联动）：喷头移向 AMS / 清料一侧（+X，AMS 挂右侧） */
  plateChangePose: { toolX: 128 },
  /** 层内扫描速率（T3-3）：沿层 bbox 边缘往返，周长参数 u 的角速度（段/秒） */
  sweepRate: 0.5,
  /** 无层索引时的估算层高范围：10 + clamped * (buildVolume - 30) */
  idleLayerZ: { min: 10, margin: 30 },
  /** 打印件方块几何高度（材质按 scale.y = h/200 生长） */
  partBlockHeight: 200,
  /** 打印件占地面宽深上限（有层索引 bbox 时取 bbox 并夹到此范围） */
  partFootprint: { min: 40, max: 150 }
};

/**
 * Bambu Lab A1 mini（公开规格：180³ 构建体积，整机约 347×315×365mm）。
 * 单立柱悬臂结构，几何与 A1 不同，双机驱动需消费各自 geometry。
 */
export const A1_MINI_GEOMETRY = {
  bodyWidthMM: 335,
  bodyDepthMM: 300,
  buildVolume: 180,
  printerHeightMM: 365,
  bedCenter: 90,
  bedTravelMM: 180,
  gantryTravelMM: 180,
  standbyPose: { toolX: -68, bedY: 62, layerZ: 30 },
  plateChangePose: { toolX: 90 },
  sweepRate: 0.5,
  idleLayerZ: { min: 8, margin: 24 },
  partBlockHeight: 140,
  partFootprint: { min: 28, max: 105 }
};

/**
 * Bambu Lab P1P / P1S（公开规格：256³ 构建体积，整机约 389×389×457mm）。
 * GLB 为 Sculta 生成的示意级结构，真实外观以官方 CAD 为准。
 */
export const P1_GEOMETRY = {
  bodyWidthMM: 389,
  bodyDepthMM: 389,
  buildVolume: 256,
  printerHeightMM: 457,
  bedCenter: 128,
  bedTravelMM: 256,
  gantryTravelMM: 256,
  standbyPose: { toolX: -96, bedY: 90, layerZ: 40 },
  plateChangePose: { toolX: 128 },
  sweepRate: 0.5,
  idleLayerZ: { min: 10, margin: 30 },
  partBlockHeight: 200,
  partFootprint: { min: 40, max: 150 }
};

/**
 * Bambu Lab X1 / X1C / X1E（公开规格：256³ 构建体积，整机约 389×389×457mm）。
 */
export const X1_GEOMETRY = {
  ...P1_GEOMETRY
};

const A1_ENTRY = {
  id: "a1",
  label: "Bambu Lab A1",
  aliases: ["a1"],
  glbPath: "/models/a1.glb",
  geometry: A1_GEOMETRY,
  layout: "gantry",
  ams: {
    kind: "lite",
    position: [420, 0, -70],
    // 参数化回退同样按官方 1:1 尺寸建模，直接使用场景毫米单位。
    scale: 1,
    glbPath: "/models/ams-lite-sculta.glb",
    // T7-11 GLB 按官方 397×208×342mm 1:1 建模、以米导出；场景以毫米计。
    glbScale: 1000
  }
};

const A1_MINI_ENTRY = {
  id: "a1mini",
  label: "Bambu Lab A1 mini",
  aliases: ["a1mini", "a1m"],
  glbPath: "/models/a1-mini-sculta.glb",
  geometry: A1_MINI_GEOMETRY,
  layout: "cantilever",
  ams: {
    kind: "lite",
    // A1 mini 宽 335mm，AMS Lite 实宽 397mm；右侧留 ~12mm 间隙。
    position: [378, 0, -58],
    scale: 1,
    glbPath: "/models/ams-lite-sculta.glb",
    // 同一份官方尺寸 GLB，A1 mini 也只做 m→mm，不再按打印机比例缩放。
    glbScale: 1000
  }
};

const P1_ENTRY = {
  id: "p1",
  label: "Bambu Lab P1P / P1S",
  aliases: ["p1", "p1p", "p1s"],
  glbPath: "/models/p1s-sculta.glb",
  geometry: P1_GEOMETRY,
  layout: "enclosed",
  ams: { kind: "standard", position: [382, 0, -18], scale: 0.72 }
};

const X1_ENTRY = {
  id: "x1",
  label: "Bambu Lab X1 / X1C / X1E",
  aliases: ["x1", "x1c", "x1e", "x1carbon"],
  glbPath: "/models/x1c-sculta.glb",
  geometry: X1_GEOMETRY,
  layout: "enclosed",
  ams: { kind: "standard", position: [382, 0, -18], scale: 0.72 }
};

/**
 * 机型注册表：id → 模型条目。
 * 顺序有意让 a1mini 位于 a1 之前，避免 "A1 mini" 被较短的 "a1" 抢先命中。
 */
export const MODEL_REGISTRY = {
  a1mini: A1_MINI_ENTRY,
  a1: A1_ENTRY,
  p1: P1_ENTRY,
  x1: X1_ENTRY
};

/** 未知机型 / 未传机型时的默认条目。 */
export const DEFAULT_MODEL_ID = "a1";

/**
 * 归一化机型名：小写并移除空白、连接符与其他符号。
 */
export function normalizeModelName(model) {
  return typeof model === "string" ? model.toLowerCase().replace(/[^a-z0-9]+/g, "") : "";
}

/**
 * `printer.model`（如 "Bambu Lab A1"、"A1 mini"、"X1C"）→ 模型条目。
 * 1. 先做完整别名精确匹配；2. 再按注册表顺序做包含匹配；
 * 3. 未传、格式异常或未知机型一律回退 A1。
 */
export function resolveModelEntry(printerModel) {
  const raw = normalizeModelName(printerModel);
  if (!raw) return MODEL_REGISTRY[DEFAULT_MODEL_ID];

  const entries = Object.values(MODEL_REGISTRY);
  const namesOf = (entry) => [entry.id, ...(entry.aliases ?? [])].map(normalizeModelName);

  const exact = entries.find((entry) => namesOf(entry).includes(raw));
  if (exact) return exact;

  const partial = entries.find((entry) => namesOf(entry).some((name) => name && raw.includes(name)));
  if (partial) return partial;

  return MODEL_REGISTRY[DEFAULT_MODEL_ID];
}

/**
 * 按机型条目与资源探测结果选择 AMS 配件实现。
 *
 * - A1 / A1 mini（`kind: "lite"`）：资源可用时优先 GLB，否则回退参数化模型；
 * - P1 / X1（`kind: "standard"`）：保持参数化标准 AMS；
 * - 无 AMS 配置：不渲染配件。
 */
export function resolveAccessoryPlan(entry, { glbAvailable = false } = {}) {
  const ams = entry?.ams;
  if (!ams) return { kind: "none", glbPath: null };

  if (ams.kind === "lite") {
    if (ams.glbPath && glbAvailable) {
      return { kind: "glb", glbPath: ams.glbPath };
    }
    return { kind: "lite", glbPath: null };
  }

  if (ams.kind === "standard") {
    return { kind: "standard", glbPath: null };
  }

  return { kind: "none", glbPath: null };
}
