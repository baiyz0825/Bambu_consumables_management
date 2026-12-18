"use client";

/**
 * 数字孪生 3D 交互拾取（T3-6a）：纯函数层，供组件与 vitest 共用。
 *
 * 分层与 T3-5 的 `state-mapping.js` 同构：
 * - 这里只做「raycast 命中 → 锚点 / 信息卡字段 / 卡片位置」的映射；
 * - 交互接线（R3F 事件、浮层渲染）在 `twin-view.js`；高亮着色复用
 *   各模型现有的锚点材质分桶路径（`state-mapping.selectionColor`）。
 *
 * 锚点契约（键与节点名正则）在 `model-manifest.js`：
 * GLB 侧由 `collectAnchorParts` 归类后打 `userData.anchor` 标记；
 * 参数化模型在 JSX 上直接写 `userData={{ anchor: ... }}`。
 * 两套模型共用同一个 `anchorFromObject` 解析（先 userData 后节点名）。
 */

import { ANCHOR_CONTRACT, ANCHOR_KEYS, classifyAnchorName } from "./model-manifest";
import { formatTempPair, normalizeRemainPct } from "../../../lib/printer-control-api";

/**
 * 从 raycast 命中的 Object3D 沿父链解析锚点。
 *
 * 两遍扫描，优先级：
 * 1. `userData.anchor`（模型侧显式标记，最可信）；
 * 2. 节点名按 `classifyAnchorName` 归类（GLB 未打标记时的兜底）。
 *
 * 顺带收集链上的 `userData.coilIndex`（AMS 槽位 0-3），用于信息卡
 * 的「当前选中料盘」高亮与切槽按钮。
 *
 * @param {import("three").Object3D|null} object
 * @returns {{ anchor: string, coilIndex: number|null }|null} 不在锚点契约内返回 null
 */
export function anchorFromObject(object) {
  if (!object) return null;

  let coilIndex = null;
  for (let node = object; node; node = node.parent) {
    const ud = node.userData || {};
    if (coilIndex === null && ud.coilIndex !== undefined && ud.coilIndex !== null) {
      const n = Number(ud.coilIndex);
      if (Number.isInteger(n) && n >= 0) coilIndex = n;
    }
    if (ANCHOR_KEYS.includes(ud.anchor)) return { anchor: ud.anchor, coilIndex };
  }

  for (let node = object; node; node = node.parent) {
    const key = typeof node.name === "string" && node.name ? classifyAnchorName(node.name) : null;
    if (key) return { anchor: key, coilIndex };
  }
  return null;
}

/** 信息卡显示尺寸估计（clamp 用；与 info-card.js 的 Tailwind 宽度保持一致）。 */
export const CARD_SIZE = { width: 264, height: 260 };

/**
 * 把卡片锚点位置（相对容器左上角，px）夹回容器可视范围。
 * 输入非法（NaN / 容器 0 尺寸）时安全回退到 margin 位置，不抛错。
 */
export function clampCardPosition(x, y, cardWidth, cardHeight, boundWidth, boundHeight, margin = 10) {
  const cw = Number(cardWidth) || 0;
  const ch = Number(cardHeight) || 0;
  const bw = Number(boundWidth) || 0;
  const bh = Number(boundHeight) || 0;
  const m = Number.isFinite(margin) ? margin : 10;

  const maxX = Math.max(m, bw - cw - m);
  const maxY = Math.max(m, bh - ch - m);
  const nx = Number.isFinite(x) ? x : m;
  const ny = Number.isFinite(y) ? y : m;
  return {
    x: Math.min(Math.max(nx, m), maxX),
    y: Math.min(Math.max(ny, m), maxY)
  };
}

/** 温度对文案：`formatTempPair` 的薄包装（null 安全）。 */
function tempText(current, target) {
  return formatTempPair(current ?? null, target ?? null).text;
}

/**
 * 组装信息卡字段（纯函数，按锚点出内容）。
 *
 * @param {string} anchor ANCHOR_KEYS 之一
 * @param {object} tw `useTwinState` 归一化快照
 * @param {object} extras 由 liveState 直取的补充字段（不新增请求）：
 *   { coilIndex, nozzleTarget, bedTarget, stageLabel, layerNum, totalLayers,
 *     progress, trayNow, trayTar, trays, hmsModules }
 * @returns {{ title: string, rows: Array<{label, value, color?, highlight?}> }|null}
 */
export function cardForAnchor(anchor, tw, extras = {}) {
  if (!ANCHOR_KEYS.includes(anchor)) return null;
  const title = ANCHOR_CONTRACT[anchor].label;
  const stageLabel = extras.stageLabel ?? "-";
  const hmsCount = tw?.hms?.count ?? 0;

  if (anchor === "toolhead") {
    return {
      title,
      rows: [
        { label: "喷嘴温度", value: tempText(tw?.nozzleTemp, extras.nozzleTarget) },
        { label: "热床温度", value: tempText(tw?.bedTemp, extras.bedTarget) },
        { label: "当前阶段", value: stageLabel }
      ]
    };
  }

  if (anchor === "bed") {
    const target = extras.bedTarget;
    return {
      title,
      rows: [
        { label: "热床温度", value: tempText(tw?.bedTemp, target) },
        { label: "目标温度", value: target === null || target === undefined ? "未设定" : `${Math.round(target)} ℃` },
        { label: "当前阶段", value: stageLabel }
      ]
    };
  }

  if (anchor === "ams") {
    const rows = (tw?.trayColors ?? []).map((hex, i) => {
      const tray = Array.isArray(extras.trays) ? extras.trays[i] : null;
      const bits = [];
      if (tray && tray.type) bits.push(String(tray.type));
      bits.push(hex);
      const remainPct = normalizeRemainPct(tray?.remain);
      if (remainPct !== null) bits.push(`${Math.round(remainPct)}%`);
      if (extras.trayNow === i) bits.push("使用中");
      else if (extras.trayTar === i) bits.push("换料目标");
      return { label: `槽位 ${i}`, value: bits.join(" · "), color: hex, highlight: extras.coilIndex === i };
    });
    const changing = extras.trayTar !== null && extras.trayTar !== undefined && extras.trayTar !== extras.trayNow;
    rows.push({
      label: "换料状态",
      value: changing ? `换料中 → 槽位 ${extras.trayTar}` : "空闲"
    });
    return { title, rows };
  }

  if (anchor === "gantry") {
    const layer =
      extras.layerNum !== null && extras.layerNum !== undefined
        ? `第 ${extras.layerNum}${extras.totalLayers != null ? ` / ${extras.totalLayers}` : ""} 层`
        : extras.progress !== null && extras.progress !== undefined
          ? `${Math.round(extras.progress)}%`
          : "-";
    return {
      title,
      rows: [
        { label: "运动阶段", value: stageLabel },
        { label: "打印进度", value: layer }
      ]
    };
  }

  // screen
  const modules = Array.isArray(extras.hmsModules) ? extras.hmsModules.filter(Boolean) : [];
  return {
    title,
    rows: [
      { label: "HMS 故障", value: hmsCount > 0 ? `${hmsCount} 条` : "无", highlight: hmsCount > 0 },
      { label: "故障模块", value: modules.length > 0 ? modules.join(" / ") : "-" }
    ]
  };
}
