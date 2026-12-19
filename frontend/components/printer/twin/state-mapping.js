"use client";

/**
 * 数字孪生统一状态映射（纯函数层，GLB 与参数化模型共用）。
 *
 * 分层原则：
 * - 这里只做「打印机状态 → 语义值」的映射：温度 → 热色、层进度 → 位姿、
 *   风扇 → 转速比、腔灯开关、AMS 料卷颜色/目标槽、HMS 模块 → 故障脉冲；
 * - 各模型组件（a1-model / a1-glb-model / ams-lite-model）只保留
 *   「把语义值应用到自己的部件」的薄层，不再各自维护一套解析逻辑。
 *
 * 输入分两档：
 * - 原始 `state`（liveState 归一化事件对象）：用于一次性解析 helper；
 * - 归一化快照 `tw`（见 `use-twin-state.js` 的 `useTwinState`）：
 *   用于每帧调用的 `printPose` / `coilStates`，避免每帧重复解析。
 *
 * 几何常量默认回退 `A1_GEOMETRY`；调用方通过 `geometry` 参数传入当前机型条目，
 * 使 A1 / A1 mini / P1 / X1 共享同一套位姿公式。
 */

import * as THREE from "three";

import { A1_GEOMETRY } from "./model-manifest";
import { AMS_LOW_REMAIN_PCT, normalizeRemainPct } from "../../../lib/printer-control-api";

const COLD = new THREE.Color("#5d6470");
const WARM = new THREE.Color("#ff8a3d");
const HOT = new THREE.Color("#ff3b30");

/** HMS ecode 前两位模块号：03 运动控制 / 05 主板 / 07 AMS / 0C 视觉。 */
export const HMS_MODULES = {
  motion: "03",
  mainboard: "05",
  ams: "07",
  vision: "0C"
};

const KNOWN_HMS_MODULES = [HMS_MODULES.motion, HMS_MODULES.mainboard, HMS_MODULES.ams];

/**
 * HMS 模块号 → GLB 锚点（`ANCHOR_KEYS`）映射（T3-5：GLB 按模块高亮）。
 *
 * - 03 运动控制 → 龙门 + 喷头（参数化模型同为立柱/横梁/喷头）；
 * - 05 主板在底座内：GLB 锚点契约没有底座分类，落到屏幕（机身唯一内嵌电子件）；
 * - 07 AMS → 料仓；
 * - 不在映射表的模块（0C 视觉 / 18 / 未知）→ 整机脉冲（见 `resolveHmsAnchors`）。
 * 参数化模型的按模块着色逻辑（a1-model）不走此表，保持原行为。
 */
export const HMS_MODULE_ANCHORS = {
  [HMS_MODULES.motion]: ["gantry", "toolhead"],
  [HMS_MODULES.mainboard]: ["screen"],
  [HMS_MODULES.ams]: ["ams"]
};

/**
 * HMS 故障 → GLB 高亮范围解析。
 * @returns {{ anchors: Set<string>, wholeMachine: boolean }}
 *          `wholeMachine` 为 true 时调用方对所有锚点（乃至整机）脉冲。
 */
export function resolveHmsAnchors(hms) {
  const anchors = new Set();
  let wholeMachine = false;
  const modules = hms?.modules instanceof Set ? hms.modules : new Set();
  modules.forEach((code) => {
    const targets = HMS_MODULE_ANCHORS[code];
    if (targets) {
      targets.forEach((key) => anchors.add(key));
    } else {
      wholeMachine = true;
    }
  });
  return { anchors, wholeMachine };
}

export function num(value) {
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

export function damp(current, target, lambda, dt) {
  return THREE.MathUtils.damp(current, target, lambda, dt);
}

/** 把温度映射成「冷灰 → 橙 → 红」（0..280℃）。每次返回新 Color，调用方按需 copy。 */
export function heatColor(celsius) {
  const c = Math.max(0, Math.min(280, Number(celsius) || 0));
  const t = c / 280;
  const cold = COLD.clone();
  const warm = WARM.clone();
  return t < 0.5 ? cold.lerp(warm, t / 0.5) : warm.lerp(HOT.clone(), (t - 0.5) / 0.5);
}

/** 固件 `RRGGBBAA` → `#RRGGBB`（非法值回退 fallback）。 */
export function normalizeTrayColor(value, fallback = "#8e8e93") {
  if (typeof value !== "string") return fallback;
  const s = value.trim().replace(/^#/, "");
  return s.length >= 6 ? `#${s.slice(0, 6)}` : fallback;
}

/** 当前使用的 AMS 槽位（tray_now），越界/缺省回退 0。 */
export function activeTrayIndex(state) {
  const n = num(state?.tray_now);
  return n !== null && n >= 0 && n < 4 ? n : 0;
}

/** 风扇转速比：>100 视为 0-255 原始值，否则按 0-100 百分比。 */
export function fanRatio(state) {
  const speed = num(state?.cooling_fan_speed) ?? 0;
  return speed > 100 ? speed / 255 : speed / 100;
}

/** 腔灯是否开启（lights.chamber_light === "on"）。 */
export function chamberLightOn(state) {
  return state?.lights?.chamber_light === "on";
}

/** 4 个 AMS 槽位颜色（缺槽回退默认灰）。 */
export function trayColors(state) {
  const trays = Array.isArray(state?.ams_trays) ? state.ams_trays.slice(0, 4) : [];
  return [0, 1, 2, 3].map((i) => normalizeTrayColor(trays[i]?.color));
}

/** 4 个 AMS 槽位余量（百分比 0..100；缺省或不可判定为 null）。 */
export function trayRemains(state) {
  const trays = Array.isArray(state?.ams_trays) ? state.ams_trays.slice(0, 4) : [];
  return [0, 1, 2, 3].map((i) => normalizeRemainPct(trays[i]?.remain));
}

/** 层进度解析：layer/total 优先，缺失时退回 progress 百分比。 */
export function progressRatio(state) {
  const layer = num(state?.layer_num);
  const total = num(state?.total_layer_num);
  const progress = num(state?.progress);
  const ratio = layer !== null && total ? layer / total : (progress ?? 0) / 100;
  return { layer, total, progress, clamped: Math.max(0, Math.min(1, ratio)) };
}

/**
 * HMS 故障解析（不含随时间变化的脉冲相位，脉冲用 `hmsPulse` 单独取）。
 * - `modules`：ecode 前两位模块号集合（大写）；
 * - `unknown`：有故障但模块号都不在已知集合里 → 整机告警。
 */
export function resolveHms(state) {
  const list = Array.isArray(state?.hms) ? state.hms : [];
  const modules = new Set(list.map((item) => String(item?.module ?? "").toUpperCase()));
  const hasKnown = KNOWN_HMS_MODULES.some((code) => modules.has(code));
  return { count: list.length, modules, hasKnown, unknown: list.length > 0 && !hasKnown };
}

/** 故障红色脉冲相位（随时间呼吸，0..0.8；无故障恒 0）。 */
export function hmsPulse(count, timeS) {
  return count > 0 ? (Math.sin(timeS * 5) * 0.5 + 0.5) * 0.8 : 0;
}

/**
 * 拾取选中锚点的高亮色（T3-6a）：蓝色呼吸；`reduced` 时恒定亮度（静态高亮，
 * 与 T3-5 的降级约定一致——拾取仍可用，只是不呼吸）。
 * 每次返回新 Color，调用方按需 copy；与 `heatColor` 同构。
 */
const SELECT_COLOR = new THREE.Color("#0a84ff");

export function selectionColor(timeS, reduced = false) {
  const intensity = reduced ? 0.45 : 0.3 + (Math.sin(timeS * 4) * 0.5 + 0.5) * 0.35;
  return SELECT_COLOR.clone().multiplyScalar(intensity);
}

/**
 * 层 bbox 矩形周长参数 u ∈ [0, 4) → 盘面坐标 (x, y)（顺时针绕四条边）。
 * 层内扫描沿边缘往返而不是走对角线：对角线会穿过打印件中心，观感失真。
 */
function perimeterPoint(x0, x1, y0, y1, u) {
  const span = ((u % 4) + 4) % 4;
  const seg = Math.min(3, Math.floor(span));
  const f = span - seg;
  if (seg === 0) return [x0 + (x1 - x0) * f, y0];
  if (seg === 1) return [x1, y0 + (y1 - y0) * f];
  if (seg === 2) return [x1 - (x1 - x0) * f, y1];
  return [x0, y1 - (y1 - y0) * f];
}

/**
 * 层内扫描相位（模块级缓存）：仅打印中推进，暂停 / 换盘时冻结在当前值，
 * 使「暂停保持当前位置静止」成立；页面在暂停中打开时从起点开始，可接受。
 */
let sweepU = 0;

/**
 * 层进度 → 打印位姿（喷头 X / 龙门 Z / 热床 Y / 打印件高度，单位 mm）。
 *
 * A1 固件不回传喷头坐标，以下全部是**估算示意**，UI 需明示（见 twin-view 角标）：
 *
 * - 有层索引且层号有效：取当前层 bbox，打印中沿层截面**边缘往返**扫描
 *   （`sweepRate` 控制速度，三角波往返、不突跳回起点）；层切换时由模型侧
 *   damp 平滑过渡到新 bbox；暂停冻结扫描位；完成 / 失败 / 空闲回待机位；
 * - 换盘层（`options.plateChange`，T3-4 传入）：喷头示意移向 AMS/清料侧，
 *   龙门与热床保持不动；
 * - 无层号但有进度：只做层高方向的粗略估算（层索引存在时按进度比例取层行，
 *   否则按 progress 百分比推算 Z），XY 静止在待机位——不再做无依据的正弦晃动；
 * - 无进度：整体待机位静止。
 *
 * `options.geometry` 为机型几何块（默认 A1）；不同机型的床中心、行程与待机位
 * 全部从该对象读取，不在公式里硬编码。
 *
 * 返回 `{ fromIndex, running, layerZ, toolX, bedY, partH }`；
 * 坐标换算：toolX = 盘面 x - 床中心，bedY = -(盘面 y - 床中心)（three.z = -打印 Y）。
 */
export function printPose(tw, layerIndex, timeS, options = {}) {
  const G = options.geometry ?? A1_GEOMETRY;
  const S = G.standbyPose;
  const rows = Array.isArray(layerIndex?.layers) ? layerIndex.layers : [];
  const plateChange = Boolean(options.plateChange);

  // —— 有层索引且当前层号有效：层 bbox 内受限扫描 ——
  if (rows.length > 0 && tw.layer !== null) {
    const row = rows[Math.max(1, Math.min(rows.length, Math.round(tw.layer))) - 1];
    const partHeight = row[0];

    if (plateChange || tw.phase === "paused") {
      // 暂停：冻结在当前扫描位置；换盘：喷头移向 AMS/清料一侧示意
      const [px, py] = perimeterPoint(row[1], row[2], row[3], row[4], sweepU);
      return {
        fromIndex: true,
        running: false,
        layerZ: partHeight,
        toolX: plateChange ? G.plateChangePose.toolX : px - G.bedCenter,
        bedY: plateChange ? 0 : -(py - G.bedCenter),
        partH: partHeight
      };
    }

    if (tw.running) {
      // 打印中：沿层截面边缘往返（三角波 0→4→0，避免每圈瞬移回起点）
      const cyc = (timeS * G.sweepRate) % 2;
      sweepU = (cyc < 1 ? cyc : 2 - cyc) * 4;
      const [px, py] = perimeterPoint(row[1], row[2], row[3], row[4], sweepU);
      return {
        fromIndex: true,
        running: true,
        layerZ: partHeight,
        toolX: px - G.bedCenter,
        bedY: -(py - G.bedCenter),
        partH: partHeight
      };
    }

    // 完成 / 失败 / 空闲：喷头与热床回待机位，打印件保持完整高度
    return {
      fromIndex: true,
      running: false,
      layerZ: S.layerZ,
      toolX: S.toolX,
      bedY: S.bedY,
      partH: partHeight
    };
  }

  // —— 无层号但有进度：只估算层高，XY 停在待机位（诚实展示：位置未知）——
  if (rows.length > 0 && tw.clamped > 0) {
    // 层索引存在时按进度比例取层行，Z 估算与 printed-object 的裁剪高度一致
    const index = Math.max(0, Math.min(rows.length - 1, Math.round(tw.clamped * rows.length) - 1));
    return {
      fromIndex: false,
      running: tw.running,
      layerZ: rows[index][0],
      toolX: plateChange ? G.plateChangePose.toolX : S.toolX,
      bedY: plateChange ? 0 : S.bedY,
      partH: rows[index][0]
    };
  }
  if (tw.clamped > 0) {
    return {
      fromIndex: false,
      running: tw.running,
      layerZ: G.idleLayerZ.min + tw.clamped * (G.buildVolume - G.idleLayerZ.margin),
      toolX: plateChange ? G.plateChangePose.toolX : S.toolX,
      bedY: plateChange ? 0 : S.bedY,
      partH: tw.clamped * G.partBlockHeight
    };
  }

  // —— 无进度：整体待机位静止 ——
  return {
    fromIndex: false,
    running: tw.running,
    layerZ: S.layerZ,
    toolX: plateChange ? G.plateChangePose.toolX : S.toolX,
    bedY: plateChange ? 0 : S.bedY,
    partH: tw.clamped * G.partBlockHeight
  };
}

/**
 * 当前热床前后位移（mm），与 `printPose(...).bedY` 保持同一口径。
 * 直接复用 `printPose`，避免热床与真实打印件各自维护扫描相位导致漂移。
 */
export function printBedY(tw, layerIndex, timeS = 0, options = {}) {
  return printPose(tw, layerIndex, timeS, options).bedY;
}

/** 余量 → 料卷径向缩放：100% 为 1，0% 为 0.5，未知保持原尺寸。 */
export function coilRemainScale(remainPct) {
  if (remainPct === null || remainPct === undefined) return 1;
  const n = Number(remainPct);
  if (!Number.isFinite(n)) return 1;
  const clamped = Math.max(0, Math.min(100, n));
  return 0.5 + 0.5 * (clamped / 100);
}

/**
 * AMS 料卷驱动状态：
 * - 颜色与余量缩放（低料提升静态亮度）；
 * - 换料目标槽（tray_tar）脉冲高亮；
 * - HMS 模块 07（AMS）或未知模块故障时四个料盘红色脉冲。
 * 返回 `[{ emissive, intensity, remainPct, scale, low }]`（按槽位 0..3）。
 */
export function coilStates(tw, timeS) {
  const hms = tw?.hms ?? { count: 0, hasKnown: false, modules: new Set() };
  const amsFault =
    hms.count > 0 && (!hms.hasKnown || hms.modules?.has?.(HMS_MODULES.ams));
  const pulse = hmsPulse(hms.count, timeS);
  const colors = Array.isArray(tw?.trayColors) ? tw.trayColors : [];
  const remains = Array.isArray(tw?.trayRemains) ? tw.trayRemains : [];
  return [0, 1, 2, 3].map((index) => {
    const hex = colors[index] ?? "#8e8e93";
    const remainPct = remains[index] ?? null;
    const scale = coilRemainScale(remainPct);
    const low = remainPct !== null && remainPct < AMS_LOW_REMAIN_PCT;
    if (amsFault) {
      return {
        emissive: new THREE.Color(pulse, 0, 0),
        intensity: 1,
        remainPct,
        scale,
        low
      };
    }
    const active = tw.targetTray !== null && tw.targetTray === index;
    return {
      emissive: new THREE.Color(hex),
      intensity: active ? 0.5 + Math.sin(timeS * 6) * 0.3 : low ? 0.28 : 0.12,
      remainPct,
      scale,
      low
    };
  });
}
