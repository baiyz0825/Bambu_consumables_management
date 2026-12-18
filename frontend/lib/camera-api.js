import { apiBaseUrl } from "./api";

/**
 * 打印机摄像头（T4-1c）：前端访问封装 + 纯函数。
 *
 * 后端端点（路径与 `backend/app/api/routers/camera.py` 严格对齐）：
 *
 * - `GET /printers/{id}/camera/frame` → 单帧 JPEG（2xx 时 body 即图片字节）；
 * - `GET /printers/{id}/camera/stream` → MJPEG 流（本前端暂用单帧轮询，
 *   `<img>` 定时刷新天然免管缓存与断流重建，且后端流失败会立即结束，
 *   轮询降级路径更稳）。
 *
 * 错误约定：`404` 打印机不存在 / 摄像头功能未启用；`502` 摄像头不可达 /
 * 认证失败 / 超时（`detail` 中文）。`<img>` onError 拿不到响应体，故 UI
 * 统一显示「摄像头不可用」占位 + 重试按钮，不区分上游错误细节。
 */

/**
 * 单帧 JPEG 的 URL（纯函数）。
 *
 * `cacheBust` 给了就追加 `?ts=...` 防止浏览器/代理缓存旧帧（定时刷新用
 * `Date.now()`）。printerId 做 encode 防异常字符破坏路径。
 */
export function cameraFrameUrl(printerId, cacheBust) {
  let url = `${apiBaseUrl()}/printers/${encodeURIComponent(String(printerId ?? "").trim())}/camera/frame`;
  if (cacheBust !== undefined && cacheBust !== null && `${cacheBust}` !== "") {
    url += `?ts=${encodeURIComponent(String(cacheBust))}`;
  }
  return url;
}

/** 可选的刷新间隔档位（秒），供 UI 渲染下拉/按钮。 */
export const CAMERA_INTERVAL_CHOICES = [1, 2, 5, 10];

/** 默认刷新间隔（秒）：约等于后端 CAMERA_MAX_FPS=2 的口径。 */
export const CAMERA_DEFAULT_INTERVAL_SEC = 2;

/**
 * 归一化刷新间隔（秒，纯函数）：非法/缺省回退 `CAMERA_DEFAULT_INTERVAL_SEC`，
 * 合法值钳到 [1, 60]（低于 1s 会把后端短连接打爆，高于 1 分钟失去"实时"意义）。
 */
export function normalizeIntervalSec(raw, fallback = CAMERA_DEFAULT_INTERVAL_SEC) {
  const value = Number(raw);
  if (!Number.isFinite(value)) return fallback;
  if (value <= 0) return fallback;
  return Math.min(60, Math.max(1, Math.round(value)));
}

/**
 * 摄像头面板状态 → 文案/样式映射（纯函数）。
 *
 * `status`: `loading`（首帧未到）| `ok`（有画面）| `error`（取帧失败）|
 * `paused`（用户暂停刷新）。
 */
export function cameraStatusMeta(status) {
  switch (status) {
    case "ok":
      return {
        label: "实时画面",
        hint: "单帧轮询刷新",
        text: "text-[#248a3d] dark:text-[#30d158]",
        dot: "bg-[#34c759]"
      };
    case "error":
      return {
        label: "摄像头不可用",
        hint: "打印机不在线、访问码不正确或 6000 端口不可达",
        text: "text-destructive",
        dot: "bg-destructive"
      };
    case "paused":
      return {
        label: "已暂停刷新",
        hint: "点击「继续」恢复画面刷新",
        text: "text-[#8a5a00] dark:text-[#ffb340]",
        dot: "bg-[#ff9500]"
      };
    case "loading":
    default:
      return {
        label: "连接摄像头…",
        hint: "正在取第一帧",
        text: "text-muted-foreground",
        dot: "bg-[#ff9500]"
      };
  }
}

/** 是否应发起下一轮定时刷新（纯函数）：暂停或不可见时停。 */
export function shouldPoll(visible, paused) {
  return Boolean(visible) && !paused;
}
