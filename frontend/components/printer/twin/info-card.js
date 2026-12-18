"use client";

/**
 * 孪生拾取信息卡（T3-6a 的浮层部分）。
 *
 * 纯展示组件：内容由 `twin/picking.js` 的 `cardForAnchor`（纯函数）组装，
 * 本组件只负责渲染——标题、字段行（可选颜色色块 / 高亮）、可选操作区
 * （AMS 切槽按钮，由 twin-view 通过两阶段确认 hook 注入）与关闭按钮。
 * 定位由调用方计算（`clampCardPosition`），这里用 absolute 定位呈现。
 */

import { Button } from "../../ui/button";

/** 关闭图标（内联 SVG，与页面其他图标同风格，不引新依赖）。 */
function CloseIcon() {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="14"
      height="14"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M18 6 6 18" />
      <path d="m6 6 12 12" />
    </svg>
  );
}

export function TwinInfoCard({ info, x, y, footer = null, onClose }) {
  if (!info) return null;

  return (
    <div
      className="pointer-events-auto absolute z-20 w-[264px] rounded-xl border border-black/[0.08] bg-white/95 p-3 shadow-lg backdrop-blur-sm dark:border-white/15 dark:bg-[#1a1e27]/95"
      style={{ left: x, top: y }}
      role="dialog"
      aria-label={`部件信息：${info.title}`}
    >
      <div className="flex items-center justify-between gap-2">
        <div className="text-sm font-semibold">{info.title}</div>
        <Button
          variant="ghost"
          size="sm"
          className="-mr-1.5 -mt-1 h-6 w-6 p-0"
          onClick={onClose}
          aria-label="关闭部件信息"
        >
          <CloseIcon />
        </Button>
      </div>
      <ul className="mt-2 space-y-1.5">
        {info.rows.map((row) => (
          <li
            key={row.label}
            className={`flex items-center justify-between gap-3 rounded-lg px-2 py-1 text-xs ${
              row.highlight ? "bg-[#0071e3]/[0.08] dark:bg-[#0a84ff]/[0.15]" : ""
            }`}
          >
            <span className="shrink-0 text-muted-foreground">{row.label}</span>
            <span className="flex min-w-0 items-center justify-end gap-1.5 text-right font-medium">
              {row.color ? (
                <span
                  className="h-3 w-3 shrink-0 rounded-sm border border-black/10 dark:border-white/20"
                  style={{ backgroundColor: row.color }}
                  aria-hidden="true"
                />
              ) : null}
              <span className="truncate" title={row.value}>
                {row.value}
              </span>
            </span>
          </li>
        ))}
      </ul>
      {footer ? <div className="mt-2 border-t border-black/[0.06] pt-2 dark:border-white/10">{footer}</div> : null}
    </div>
  );
}
