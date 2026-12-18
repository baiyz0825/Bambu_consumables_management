import { fetchJson } from "./api";

/**
 * Bambu Studio 预设同步 API 封装（T4-6，设置页「Studio 预设」卡片）。
 *
 * 端点来源（路径与请求体严格对齐后端 `backend/app/api/routers/studio.py`，
 * 不要自行改写）：
 *
 * - `GET  /studio/status`                → { available, path, accounts, categories, backup_dir, message }
 * - `GET  /studio/presets?category=`     → { category, presets: [{name, file, mtime, size}] }
 * - `GET  /studio/presets/content?category=&name=` → { category, name, file, mtime, data }
 * - `GET  /studio/presets/changed?category=&name=&since_mtime=` →
 *      { changed, current_mtime, last_app_known_mtime, externally_modified }
 * - `GET  /studio/presets/backups?category=&name=` → { backups: [{file, mtime, size}], preset_mtime }
 * - `POST /studio/presets/backup`        → { backup_file, kept, note, ... }
 * - `POST /studio/presets/restore`（两阶段）→
 *      首调 { require_confirm: true, confirm_token, action, impact, would_* }；
 *      带码二次调用 { restored: true, snapshot, note, ... }。
 *
 * 错误约定：`503` 配置目录 / 账号缺失；`404` 预设或备份不存在；
 * `422` 类别 / 名称非法或 JSON 无效；`400` 恢复确认码非法 / 过期 / 重放。
 */

export const STUDIO_CATEGORIES = [
  { key: "filament", label: "耗材预设" },
  { key: "print", label: "打印工艺" },
  { key: "machine", label: "打印机配置" },
  { key: "printer", label: "打印机型号" }
];

/** Studio 状态（配置目录是否找到）。 */
export function getStudioStatus() {
  return fetchJson("/studio/status");
}

/** 某类别下的预设列表（名称 / mtime / 大小）。 */
export function listPresets(category) {
  const path = `/studio/presets?category=${encodeURIComponent(String(category ?? ""))}`;
  return fetchJson(path);
}

/** 读取一个预设的 JSON 内容（前端只预览前 N 个键，见 `previewKeys`）。 */
export function getPresetContent(category, name) {
  const query = new URLSearchParams({ category: String(category ?? ""), name: String(name ?? "") });
  return fetchJson(`/studio/presets/content?${query.toString()}`);
}

/** 冲突检测（轮询）：mtime 是否变化 + 是否被 Studio 外部修改过。 */
export function getChanged(category, name, sinceMtime) {
  const query = new URLSearchParams({ category: String(category ?? ""), name: String(name ?? "") });
  if (sinceMtime !== null && sinceMtime !== undefined) {
    query.set("since_mtime", String(sinceMtime));
  }
  return fetchJson(`/studio/presets/changed?${query.toString()}`);
}

/** 某预设的可用备份列表（新→旧）。 */
export function listBackups(category, name) {
  const query = new URLSearchParams({ category: String(category ?? ""), name: String(name ?? "") });
  return fetchJson(`/studio/presets/backups?${query.toString()}`);
}

/** 备份一个预设（只读复制到应用数据目录，超量自动轮转）。 */
export function backupPreset(category, name) {
  return fetchJson("/studio/presets/backup", {
    method: "POST",
    body: JSON.stringify({ category, name })
  });
}

/**
 * 恢复一个预设（两阶段）：`confirmToken` 为空时首调（返回 require_confirm），
 * 用户点确认后带码重放。与 printer-control-api 的 `pickConfirmRequest` 兼容。
 */
export function restorePreset(category, name, backup, confirmToken) {
  const body = { category, name, backup };
  if (confirmToken) body.confirm_token = confirmToken;
  return fetchJson("/studio/presets/restore", {
    method: "POST",
    body: JSON.stringify(body)
  });
}

// ---------------------------------------------------------------------------
// 纯函数（供组件与测试共用）
// ---------------------------------------------------------------------------

/** 值的预览格式：字符串直接展示，其余 JSON 压缩；超长截断。 */
export function formatPresetValue(value, maxLen = 60) {
  let text;
  if (typeof value === "string") text = value;
  else if (value === null || value === undefined) text = String(value);
  else {
    try {
      text = JSON.stringify(value);
    } catch {
      text = String(value);
    }
  }
  return text.length <= maxLen ? text : `${text.slice(0, maxLen - 1)}…`;
}

/**
 * 预设正文预览：取前 `limit` 个键（保持 JSON 原始键序），返回
 * `[键, 展示值]` 数组，供设置页「预览前 N 键」。
 */
export function previewKeys(data, limit = 20) {
  if (!data || typeof data !== "object" || Array.isArray(data)) return [];
  return Object.keys(data)
    .slice(0, Math.max(0, limit))
    .map((key) => [key, formatPresetValue(data[key])]);
}

/** mtime（秒，服务端口径）→ 本地时间字符串；空值返回「—」。 */
export function formatPresetMtime(mtime) {
  const n = Number(mtime);
  if (!Number.isFinite(n) || n <= 0) return "—";
  return new Date(n * 1000).toLocaleString();
}

/** 字节数 → 人类可读大小。 */
export function formatPresetSize(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return "—";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

/** 恢复确认弹窗里 `would_*` 键 → 中文标签（printer-control-api 未覆盖本组键）。 */
export function translateWouldLabels(details) {
  const labels = {
    would_category: "预设类别",
    would_preset: "预设名",
    would_backup: "备份文件"
  };
  return (details ?? []).map(([label, value]) => [labels[label] ?? label, value]);
}
