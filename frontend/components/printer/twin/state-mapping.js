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
 * 几何常量来自 `model-manifest.js`（当前消费 A1_GEOMETRY；
 * 新机型几何不同时应把 geometry 作为参数传入而非在此硬编码）。
 */

import * as THREE from "three";

import { A1_GEOMETRY } from "./model-manifest";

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
 * 层进度 → 打印位姿（喷头 Z / 喷头 X / 热床 Y / 打印件高度，单位 mm）。
 *
 * - 有层索引（合盘产物）且 layer 有效：取当前层 bbox，层内沿对角线匀速插值
 *   （刻意取舍：没有逐条轨迹，按时间扫过层截面比悬停中心更接近真实观感）；
 * - 无层索引：层高按总进度推算，喷头/热床做正弦摆动示意打印中。
 */
export function printPose(tw, layerIndex, timeS) {
  const G = A1_GEOMETRY;
  const rows = layerIndex?.layers ?? null;
  if (rows && rows.length > 0 && tw.layer !== null) {
    const row = rows[Math.max(1, Math.min(rows.length, Math.round(tw.layer))) - 1];
    const fraction = tw.running ? (timeS * 0.35) % 1 : 0.5;
    const printX = row[1] + (row[2] - row[1]) * fraction;
    const printY = row[3] + (row[4] - row[3]) * fraction;
    return {
      fromIndex: true,
      running: tw.running,
      layerZ: row[0],
      toolX: printX - G.bedCenter,
      bedY: -(printY - G.bedCenter),
      partH: row[0]
    };
  }
  return {
    fromIndex: false,
    running: tw.running,
    layerZ: G.idleLayerZ.min + tw.clamped * (G.buildVolume - G.idleLayerZ.margin),
    toolX: tw.running ? Math.sin(timeS * G.idleSway.toolX.freq) * G.idleSway.toolX.amp : 0,
    bedY: tw.running ? Math.sin(timeS * G.idleSway.bedY.freq) * G.idleSway.bedY.amp : 0,
    partH: tw.clamped * G.partBlockHeight
  };
}

/**
 * AMS 料卷自发光状态：换料目标槽（tray_tar）脉冲高亮；
 * HMS 模块 07（AMS）或未知模块故障时四个料盘红色脉冲。
 * 返回 `[{ emissive: THREE.Color, intensity: number }]`（按槽位 0..3）。
 */
export function coilStates(tw, timeS) {
  const amsFault =
    tw.hms.count > 0 && (!tw.hms.hasKnown || tw.hms.modules.has(HMS_MODULES.ams));
  const pulse = hmsPulse(tw.hms.count, timeS);
  return tw.trayColors.map((hex, index) => {
    if (amsFault) {
      return { emissive: new THREE.Color(pulse, 0, 0), intensity: 1 };
    }
    const active = tw.targetTray !== null && tw.targetTray === index;
    return {
      emissive: new THREE.Color(hex),
      intensity: active ? 0.5 + Math.sin(timeS * 6) * 0.3 : 0.12
    };
  });
}
