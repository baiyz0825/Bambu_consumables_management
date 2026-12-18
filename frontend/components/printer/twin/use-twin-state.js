"use client";

/**
 * `gcode_state` → 运动阶段：running / paused / finished / failed / idle。
 * 只区分 printPose 需要的档位；PREPARE / SLICING / 未知值按 idle 兜底。
 */
function motionPhase(gcodeState) {
  const key = String(gcodeState ?? "").trim().toUpperCase();
  if (key === "RUNNING") return "running";
  if (key === "PAUSE" || key === "PAUSED") return "paused";
  if (key === "FINISH" || key === "FINISHED") return "finished";
  if (key === "FAILED") return "failed";
  return "idle";
}

/**
 * 数字孪生公共状态 hook。
 *
 * 把原始 `liveState` 归一化成 `tw` 快照（解析一次、两个模型共用），
 * 取代原先 GLB / 参数化 / AMS 组件各自在 useFrame 里重复解析的做法。
 * `state` 变化（新事件到达）时整体重算；帧内逻辑只读快照。
 */

import { useMemo } from "react";

import {
  activeTrayIndex,
  chamberLightOn,
  fanRatio,
  normalizeTrayColor,
  num,
  progressRatio,
  resolveHms,
  trayColors,
  trayRemains
} from "./state-mapping";

/**
 * @returns {object} tw —— 归一化驱动快照：
 *   phase / running / nozzleTemp / bedTemp / fanRatio / lightOn /
 *   trayColors (hex × 4) / activeTray / targetTray /
 *   layer / total / clamped / hms { count, modules, hasKnown, unknown }
 */
export function useTwinState(state) {
  return useMemo(() => {
    const hms = resolveHms(state);
    const { layer, total, clamped } = progressRatio(state);
    return {
      // 运动阶段（T3-3）：printPose 据此决定「扫描 / 冻结 / 回待机位」；
      // PREPARE / SLICING / 未知值一律按 idle 处理（喷头回待机位）
      phase: motionPhase(state?.gcode_state),
      running: state?.gcode_state === "RUNNING",
      nozzleTemp: num(state?.nozzle_temper) ?? 0,
      bedTemp: num(state?.bed_temper) ?? 0,
      fanRatio: fanRatio(state),
      lightOn: chamberLightOn(state),
      trayColors: trayColors(state),
      trayRemains: trayRemains(state),
      // 打印件方块缺色时的兜底（与 AMS 槽位默认灰一致）
      partColor: normalizeTrayColor(
        (Array.isArray(state?.ams_trays) ? state.ams_trays[activeTrayIndex(state)] : null)?.color,
        "#8e8e93"
      ),
      activeTray: activeTrayIndex(state),
      targetTray: num(state?.tray_tar),
      layer,
      total,
      clamped,
      hms
    };
  }, [state]);
}
