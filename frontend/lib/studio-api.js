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
 * - `GET  /studio/calibrations?category=&name=` → { calibrations: [...] }
 * - `POST /studio/calibrations/write`（两阶段）→
 *      首调 { require_confirm, confirm_token, action, impact, would_*, preview }；
 *      带码二次调用 { calibration_id, backup_file, before, after, changes, ... }。
 * - `POST /studio/calibrations/{id}/rollback`（两阶段）→
 *      首调 { require_confirm, confirm_token, action, impact, would_* }；
 *      带码二次调用 { restored, rolled_back, rollback_snapshot_file, ... }。
 *
 * 错误约定：`503` 配置目录 / 账号缺失；`404` 预设或备份不存在；
 * `422` 类别 / 名称非法、JSON 无效或校准值越界；`409` 写锁冲突 / 预设已被修改 /
 * 记录已回滚；`400` 确认码非法 / 过期 / 重放。
 */

export const STUDIO_CATEGORIES = [
  { key: "filament", label: "耗材预设" },
  { key: "print", label: "打印工艺" },
  { key: "machine", label: "打印机配置" },
  { key: "printer", label: "打印机型号" }
];

/** 校准类型（与后端 `CALIBRATION_TYPE_LABELS` 对齐；`other` 不在表单中单独提供）。 */
export const CALIBRATION_TYPES = [
  { key: "temperature", label: "温度" },
  { key: "flow", label: "流量" },
  { key: "pressure_advance", label: "压力提前" },
  { key: "combined", label: "组合" }
];

/**
 * 校准字段白名单（与后端 `backend/app/services/studio_calibration.py`
 * 的 `CALIBRATION_FIELDS` 保持一致；后端仍是最终校验权威）。
 */
export const CALIBRATION_FIELDS = [
  {
    key: "nozzle_temperature",
    label: "喷嘴温度",
    group: "temperature",
    unit: "°C",
    min: 150,
    max: 350,
    step: 1,
    integer: true
  },
  {
    key: "nozzle_temperature_initial_layer",
    label: "首层喷嘴温度",
    group: "temperature",
    unit: "°C",
    min: 150,
    max: 350,
    step: 1,
    integer: true
  },
  {
    key: "nozzle_temperature_range_low",
    label: "喷嘴温度下限",
    group: "temperature",
    unit: "°C",
    min: 150,
    max: 350,
    step: 1,
    integer: true
  },
  {
    key: "nozzle_temperature_range_high",
    label: "喷嘴温度上限",
    group: "temperature",
    unit: "°C",
    min: 150,
    max: 350,
    step: 1,
    integer: true
  },
  {
    key: "filament_flow_ratio",
    label: "耗材流量系数",
    group: "flow",
    unit: "",
    min: 0.5,
    max: 1.5,
    step: 0.001,
    integer: false
  },
  {
    key: "pressure_advance",
    label: "压力提前量（PA）",
    group: "pressure_advance",
    unit: "",
    min: 0,
    max: 0.2,
    step: 0.001,
    integer: false
  }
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

/** 某预设的校准写回历史（新→旧；可按需传 limit）。 */
export function listCalibrations(category, name, limit = 50) {
  const query = new URLSearchParams();
  if (category) query.set("category", String(category));
  if (name) query.set("name", String(name));
  if (limit !== null && limit !== undefined) query.set("limit", String(limit));
  return fetchJson(`/studio/calibrations?${query.toString()}`);
}

/**
 * 把校准结果写回耗材预设（两阶段）：`confirmToken` 为空时首调（返回
 * `require_confirm`），用户确认后带码二次调用。`expectedMtime` 用于乐观
 * 并发校验：若期间 Studio 又保存过该预设，后端返回 409。
 */
export function writeCalibration({
  category = "filament",
  name,
  calibrationType,
  values,
  note,
  expectedMtime,
  confirmToken
}) {
  const body = { category, name, values };
  if (calibrationType) body.calibration_type = calibrationType;
  if (note) body.note = note;
  if (expectedMtime !== null && expectedMtime !== undefined) {
    body.expected_mtime = expectedMtime;
  }
  if (confirmToken) body.confirm_token = confirmToken;
  return fetchJson("/studio/calibrations/write", {
    method: "POST",
    body: JSON.stringify(body)
  });
}

/** 按校准记录回滚（两阶段）；`confirmToken` 为空时首调返回确认信息。 */
export function rollbackCalibration(calibrationId, confirmToken) {
  const body = {};
  if (confirmToken) body.confirm_token = confirmToken;
  return fetchJson(
    `/studio/calibrations/${encodeURIComponent(String(calibrationId ?? ""))}/rollback`,
    { method: "POST", body: JSON.stringify(body) }
  );
}

// ---------------------------------------------------------------------------
// 纯函数（供组件与测试共用）
// ---------------------------------------------------------------------------

/** 某校准类型可填写的字段列表；未知类型返回空数组。 */
export function fieldsForCalibrationType(type, fields = CALIBRATION_FIELDS) {
  if (type === "combined") return fields;
  return fields.filter((field) => field.group === type);
}

/** 读取预设某个校准字段的当前标量值（数组取第一项）；无法解析返回 null。 */
export function extractCalibrationValue(data, key) {
  const raw = data && typeof data === "object" ? data[key] : undefined;
  const first = Array.isArray(raw) ? raw[0] : raw;
  if (typeof first === "number") return Number.isFinite(first) ? first : null;
  if (typeof first === "string" && first.trim() !== "") {
    const number = Number(first.trim());
    return Number.isFinite(number) ? number : null;
  }
  return null;
}

/**
 * 校验表单输入：空白表示「不改该字段」；否则必须是范围内数字（温度字段须整数）。
 * @returns {{ values: Record<string, number>, errors: Record<string, string> }}
 */
export function validateCalibrationInputs(inputs, fields = CALIBRATION_FIELDS) {
  const values = {};
  const errors = {};
  for (const field of fields) {
    const raw = inputs ? inputs[field.key] : undefined;
    if (raw === null || raw === undefined) continue;
    const text = typeof raw === "string" ? raw.trim() : raw;
    if (text === "") continue;
    const number = typeof text === "number" ? text : Number(text);
    if (!Number.isFinite(number)) {
      errors[field.key] = "请输入数字";
      continue;
    }
    if (field.integer && !Number.isInteger(number)) {
      errors[field.key] = "必须是整数";
      continue;
    }
    const unit = field.unit ? ` ${field.unit}` : "";
    if (number < field.min || number > field.max) {
      errors[field.key] = `需在 ${field.min}–${field.max}${unit} 之间`;
      continue;
    }
    values[field.key] = number;
  }
  if (Object.keys(errors).length === 0 && Object.keys(values).length === 0) {
    errors._form = "至少填写一个校准字段";
  }
  return { values, errors };
}

/** 校准值展示：空值「—」，整数字段去小数点，带单位时追加单位。 */
export function formatCalibrationValue(value, field) {
  if (value === null || value === undefined || value === "") return "—";
  const number = Number(value);
  if (!Number.isFinite(number)) return String(value);
  const text =
    field?.integer || Number.isInteger(number) ? String(Math.trunc(number)) : String(number);
  return field?.unit ? `${text} ${field.unit}` : text;
}

/**
 * 校准记录 → 变更行列表（按白名单字段顺序）。
 * 支持直接传 `{ before, after }` 或后端返回的校准记录对象。
 */
export function summarizeCalibrationChanges(record, fields = CALIBRATION_FIELDS) {
  const before = record?.before ?? {};
  const after = record?.after ?? {};
  const rows = [];
  for (const field of fields) {
    if (!(field.key in before) && !(field.key in after)) continue;
    const beforeValue = before[field.key] ?? null;
    const afterValue = after[field.key] ?? null;
    const beforeText = formatCalibrationValue(beforeValue, field);
    const afterText = formatCalibrationValue(afterValue, field);
    rows.push({
      key: field.key,
      label: field.label,
      before: beforeValue,
      after: afterValue,
      beforeText,
      afterText,
      text: `${beforeText} → ${afterText}`
    });
  }
  return rows;
}

const CALIBRATION_TYPE_LABELS = {
  temperature: "温度",
  flow: "流量",
  pressure_advance: "压力提前",
  combined: "组合",
  other: "其他"
};

/** 校准类型中文标签（未知值原样返回）。 */
export function calibrationTypeLabel(type) {
  return CALIBRATION_TYPE_LABELS[type] ?? type ?? "其他";
}

/** ISO 时间字符串 → 本地时间（空/非法返回「—」）。 */
export function formatCalibrationTime(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString();
}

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
    would_backup: "备份文件",
    would_calibration_id: "校准记录",
    would_calibration_type: "校准类型",
    would_changes: "字段变化",
    would_note: "备注"
  };
  return (details ?? []).map(([label, value]) => [labels[label] ?? label, value]);
}
