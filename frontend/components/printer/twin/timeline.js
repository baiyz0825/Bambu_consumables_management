"use client";

/**
 * 层动作时间轴（T3-4）：换盘与层内动作的纯展示组件。
 *
 * 数据来源是层索引 payload（`GET /plate-merger/artifacts/{id}/layers`）：
 * - v2（schema_version = 2）：`plate_changes` / `layer_actions` / `plate_count`，
 *   分别驱动换盘分隔标记、动作标记与盘号标签；
 * - v1（旧结构）：没有上述字段 → 优雅降级为基础进度条；
 * - payload 缺失 / 结构不符 → 返回 null，调用方无需判空。
 *
 * 颜色语义（Apple 风格，克制用色）：
 * - 已完成区间 Apple 蓝 #0071e3，未完成区间浅灰；
 * - pause 暂停 → 橙 #ff9500；color_change 换色 → 紫 #af52de；custom 自定义 → 灰 #8e8e93。
 */

import { useMemo, useState } from "react";

import { toNumber } from "../../../lib/printer-control-api";

/** 层内动作的展示元数据：文案 + 标记色。 */
const ACTION_META = {
  pause: { label: "暂停打印", color: "#ff9500" },
  color_change: { label: "换色", color: "#af52de" },
  custom: { label: "自定义 G-code", color: "#8e8e93" }
};

function toInt(value) {
  const n = toNumber(value);
  return n === null ? null : Math.round(n);
}

/** 把 v2 / v1 层索引收敛成时间轴需要的三类数据；不可用返回 null。 */
function normalizeLayerIndex(layerIndex) {
  if (!layerIndex || typeof layerIndex !== "object") return null;
  const rows = Array.isArray(layerIndex.layers) ? layerIndex.layers : [];
  const count = toInt(layerIndex.count) ?? rows.length;
  if (!count || count <= 0) return null;

  const plateChanges = (Array.isArray(layerIndex.plate_changes) ? layerIndex.plate_changes : [])
    .map((pc) => ({
      layer: toInt(pc?.layer_index),
      plate: toInt(pc?.plate_index),
      z: toNumber(pc?.z)
    }))
    .filter((pc) => pc.layer !== null && pc.layer >= 1 && pc.layer <= count)
    // 后端已按 layer_index 升序生成，这里防御性排序，标记不互相压位
    .sort((a, b) => a.layer - b.layer);

  const actions = (Array.isArray(layerIndex.layer_actions) ? layerIndex.layer_actions : [])
    .map((a) => ({
      layer: toInt(a?.layer_index),
      type: String(a?.type || ""),
      extruder: toInt(a?.extruder),
      color: a?.color != null ? String(a.color) : null,
      gcode: a?.gcode != null ? String(a.gcode) : null
    }))
    .filter((a) => a.layer !== null && a.layer >= 1 && a.layer <= count && ACTION_META[a.type])
    .sort((a, b) => a.layer - b.layer);

  // 总盘数：优先 payload；缺失时用换盘标记的最大盘号推一个下限
  const plateCount =
    toInt(layerIndex.plate_count) ??
    (plateChanges.length > 0 ? Math.max(...plateChanges.map((pc) => pc.plate ?? 1)) + 1 : 1);

  // 是否为 v2 结构（决定是否画标记；旧结构只画基础进度条）
  const enhanced = plateChanges.length > 0 || actions.length > 0;

  return { count, plateChanges, actions, plateCount, enhanced };
}

/**
 * 换盘状态判定（供面板状态卡 / TwinView 角标共用）：
 * 当前层是否落在换盘层上。优先用 v2 的 `plate_changes`，
 * 缺失时回退 `layer_meta[n-1].is_plate_change`。
 *
 * @returns {{active: boolean, fromPlate: number, toPlate: number, layer: number} | null}
 *          payload 不可用时返回 null。
 */
export function resolvePlateChange(layerIndex, currentLayer) {
  if (!layerIndex || typeof layerIndex !== "object") return null;
  const rows = Array.isArray(layerIndex.layers) ? layerIndex.layers : [];
  const count = toInt(layerIndex.count) ?? rows.length;
  const layer = toInt(currentLayer);
  if (!count || layer === null || layer < 1 || layer > count) return null;

  const plateChanges = (Array.isArray(layerIndex.plate_changes) ? layerIndex.plate_changes : [])
    .map((pc) => ({ layer: toInt(pc?.layer_index), plate: toInt(pc?.plate_index) }))
    .filter((pc) => pc.layer !== null && pc.layer >= 1 && pc.layer <= count)
    .sort((a, b) => a.layer - b.layer);

  const hit = plateChanges.find((pc) => pc.layer === layer);
  if (hit) {
    // 上一盘号：取上一个换盘标记的盘号，没有则视作第 1 盘
    const prev = plateChanges[plateChanges.indexOf(hit) - 1];
    return {
      active: true,
      fromPlate: prev?.plate ?? 1,
      toPlate: hit.plate ?? plateChanges.indexOf(hit) + 2,
      layer
    };
  }

  // v2 换盘标记缺失时回退 layer_meta 的 is_plate_change（只报激活，报不了盘号变化）。
  // 注意后端把「首盘开始」也标成 is_plate_change=true（layer_meta[0]），
  // 第 1 层不是换盘，必须排除，否则单盘任务首层会误报「换盘中」。
  const meta = Array.isArray(layerIndex.layer_meta) ? layerIndex.layer_meta[layer - 1] : null;
  if (layer > 1 && meta?.is_plate_change) {
    return { active: true, fromPlate: null, toPlate: null, layer };
  }
  return { active: false, fromPlate: null, toPlate: null, layer };
}

/** 层号 → 轨道上的横向百分比（层 n 占据第 n 个刻度段）。 */
function layerPosition(layer, count) {
  return ((layer - 1) / count) * 100;
}

/** 单个轨道标记：色点 / 分隔线 + hover 提示。 */
function Marker({ position, tone = "dot", color, active, onActivate, onDeactivate, children }) {
  return (
    <div
      className="group absolute top-1/2 z-10 -translate-x-1/2 -translate-y-1/2"
      style={{ left: `${position}%` }}
      onMouseEnter={onActivate}
      onMouseLeave={onDeactivate}
      onFocus={onActivate}
      onBlur={onDeactivate}
    >
      <button
        type="button"
        tabIndex={0}
        aria-label="查看标记详情"
        onClick={(event) => {
          event.stopPropagation(); // 不触发轨道的 scrub
          onActivate?.();
        }}
        className="flex cursor-default items-center justify-center outline-none"
        style={tone === "dot" ? undefined : { height: "100%" }}
      >
        {tone === "dot" ? (
          <span
            className="block h-2.5 w-2.5 rounded-full ring-2 ring-white transition-transform group-hover:scale-125 dark:ring-[#1d1d1f]"
            style={{ backgroundColor: color }}
          />
        ) : (
          <span className="block h-4 w-0.5 rounded-full" style={{ backgroundColor: color }} />
        )}
      </button>
      {active ? (
        <div className="pointer-events-none absolute bottom-full left-1/2 z-20 mb-2 w-max max-w-[240px] -translate-x-1/2 rounded-lg bg-[#1d1d1f]/95 px-3 py-2 text-left text-xs text-white shadow-lg dark:bg-white/95 dark:text-[#1d1d1f]">
          {children}
        </div>
      ) : null}
    </div>
  );
}

/**
 * 层动作时间轴。
 *
 * @param {object}   layerIndex   层索引 payload（v2 或 v1），缺省时组件返回 null
 * @param {number}   currentLayer 当前层数（实时状态 layer_num），缺省视为尚未开始
 * @param {function} onScrubLayer 可选拖拽回调（本期默认不接，接了才启用点击轨道跳层）
 */
export function LayerTimeline({ layerIndex = null, currentLayer = null, onScrubLayer = null, className = "" }) {
  const data = useMemo(() => normalizeLayerIndex(layerIndex), [layerIndex]);
  const [active, setActive] = useState(null);

  if (!data) return null;

  const { count, plateChanges, actions, plateCount, enhanced } = data;
  const cur = Math.max(0, Math.min(count, toInt(currentLayer) ?? 0));
  const pct = (cur / count) * 100;

  const handleScrub = (event) => {
    if (typeof onScrubLayer !== "function") return;
    const rect = event.currentTarget.getBoundingClientRect();
    const ratio = rect.width > 0 ? (event.clientX - rect.left) / rect.width : 0;
    const layer = Math.max(1, Math.min(count, Math.round(ratio * count)));
    onScrubLayer(layer);
  };

  return (
    <div className={className}>
      <div className="flex items-center justify-between text-sm">
        <span className="text-muted-foreground">层动作时间轴</span>
        <span className="font-mono text-xs tabular-nums text-muted-foreground">
          {enhanced ? `${plateCount} 盘 · ${count} 层` : `${count} 层`}
        </span>
      </div>

      <div className="relative mt-2">
        {/* 轨道：浅灰底 = 未完成；蓝色覆盖 = 已完成（<= 当前层） */}
        <div
          className={`relative h-2.5 w-full overflow-visible rounded-full bg-black/[0.08] dark:bg-white/15 ${
            typeof onScrubLayer === "function" ? "cursor-pointer" : ""
          }`}
          onClick={handleScrub}
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={count}
          aria-valuenow={cur}
          aria-label="层进度时间轴"
        >
          <div
            className="absolute inset-y-0 left-0 rounded-full bg-[#0071e3] transition-[width] duration-500"
            style={{ width: `${pct}%` }}
          />
          {/* 当前层游标 */}
          <div
            className="absolute top-1/2 z-10 h-3.5 w-0.5 -translate-x-1/2 -translate-y-1/2 rounded-full bg-foreground transition-[left] duration-500 dark:bg-white"
            style={{ left: `${pct}%` }}
          />

          {/* 换盘分隔标记：竖线 + 轨道下方的盘号标签 */}
          {plateChanges.map((pc, idx) => (
            <Marker
              key={`pc-${pc.layer}-${idx}`}
              position={layerPosition(pc.layer, count)}
              tone="divider"
              color="#0071e3"
              active={active?.kind === "plate" && active.index === idx}
              onActivate={() => setActive({ kind: "plate", index: idx })}
              onDeactivate={() => setActive(null)}
            >
              <div className="font-medium">换盘 · 第 {pc.layer} 层</div>
              <div className="mt-0.5 text-white/70 dark:text-[#1d1d1f]/70">
                切换至盘 {pc.plate ?? "-"} / {plateCount}
                {pc.z !== null ? ` · Z ${pc.z.toFixed(2)} mm` : ""}
              </div>
            </Marker>
          ))}

          {/* 层内动作标记：pause / color_change / custom 色点 */}
          {actions.map((action, idx) => {
            const meta = ACTION_META[action.type];
            return (
              <Marker
                key={`act-${action.layer}-${action.type}-${idx}`}
                position={layerPosition(action.layer, count)}
                tone="dot"
                color={meta.color}
                active={active?.kind === "action" && active.index === idx}
                onActivate={() => setActive({ kind: "action", index: idx })}
                onDeactivate={() => setActive(null)}
              >
                <div className="font-medium">
                  {meta.label} · 第 {action.layer} 层
                </div>
                <div className="mt-0.5 text-white/70 dark:text-[#1d1d1f]/70">
                  {action.extruder !== null ? `耗材 #${action.extruder}` : "耗材未知"}
                  {action.color ? ` · ${action.color}` : ""}
                  {action.gcode ? ` · ${action.gcode.length > 60 ? `${action.gcode.slice(0, 60)}…` : action.gcode}` : ""}
                </div>
              </Marker>
            );
          })}
        </div>

        {/* 盘号标签（换盘处；首盘起点不画） */}
        {plateChanges.length > 0 ? (
          <div className="relative mt-2 h-4">
            {plateChanges.map((pc, idx) => (
              <span
                key={`pc-label-${pc.layer}-${idx}`}
                className="absolute -translate-x-1/2 whitespace-nowrap rounded-full bg-[#0071e3]/10 px-1.5 py-0.5 text-[10px] font-medium leading-none text-[#0071e3] dark:bg-[#0a84ff]/15 dark:text-[#0a84ff]"
                style={{ left: `${layerPosition(pc.layer, count)}%` }}
              >
                盘 {pc.plate ?? idx + 2}/{plateCount}
              </span>
            ))}
          </div>
        ) : (
          <div className="mt-1 flex justify-between font-mono text-[10px] tabular-nums text-muted-foreground">
            <span>第 1 层</span>
            <span>第 {count} 层</span>
          </div>
        )}
      </div>

      {/* 图例（仅在有动作标记时出现，克制信息量） */}
      {actions.length > 0 ? (
        <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
          {Object.entries(ACTION_META).map(([key, meta]) =>
            actions.some((a) => a.type === key) ? (
              <span key={key} className="flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full" style={{ backgroundColor: meta.color }} />
                {meta.label}
              </span>
            ) : null
          )}
        </div>
      ) : null}
    </div>
  );
}
