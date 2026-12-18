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
 * 1. 在 `MODEL_REGISTRY` 增加条目（`id` 用于 `printer.model` 模糊匹配）；
 * 2. 在 `twin-view.js` 的 `MODEL_IMPLEMENTATIONS` 绑定该机型的组件实现；
 * 3. 若几何常量不同，为该机型提供独立的 geometry 块并在 state-mapping 消费。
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
    const key = classifyAnchorName(node.name || "");
    if (key) {
      buckets[key].push(node);
      return;
    }
    node.children.forEach((child) => visit(child, depth + 1));
  };

  root.children.forEach((child) => visit(child, 0));
  return buckets;
}

/**
 * A1 几何/驱动常量（单位 mm，坐标系与参数化模型一致：
 * three.x = 打印 X，three.y = 打印 Z 高度，three.z = -打印 Y）。
 * 尺寸来源：A1 公开规格 —— 打印体积 256³，整机高 430。
 */
export const A1_GEOMETRY = {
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

const A1_ENTRY = {
  id: "a1",
  label: "Bambu Lab A1",
  glbPath: "/models/a1.glb",
  geometry: A1_GEOMETRY,
  /** GLB 缺少 AMS Lite：叠加参数化 AMS（merge_ams_model.py 合并后可关闭） */
  needsAmsOverlay: true
};

/** 机型注册表：id → 模型条目。`printer.model` 归一化后包含 id 即命中。 */
export const MODEL_REGISTRY = {
  a1: A1_ENTRY
};

/** 未知机型 / 未传机型时的默认条目。 */
export const DEFAULT_MODEL_ID = "a1";

/**
 * `printer.model`（如 "A1"、"A1 mini"、"X1C"）→ 模型条目。
 * 匹配规则：小写并去空白/连接符后包含条目 id；未命中回退默认机型。
 */
export function resolveModelEntry(printerModel) {
  const raw =
    typeof printerModel === "string"
      ? printerModel.toLowerCase().replace(/[\s_-]+/g, "")
      : "";
  if (raw) {
    for (const entry of Object.values(MODEL_REGISTRY)) {
      if (raw.includes(entry.id)) return entry;
    }
  }
  return MODEL_REGISTRY[DEFAULT_MODEL_ID];
}
