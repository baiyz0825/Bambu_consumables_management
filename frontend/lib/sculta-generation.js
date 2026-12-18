/**
 * T7-3 Sculta 参数化生成的前端纯函数。
 *
 * 参数合法性的最终裁决仍在后端；这里只负责表单初值、范围提示、
 * Content-Disposition 文件名解析等可单测逻辑。
 */

/** 从 Content-Disposition 解析下载文件名（去掉路径成分，失败回退）。 */
export function parseContentDispositionFilename(header, fallback = "part-custom.stl") {
  const raw = String(header ?? "");
  let candidate = "";
  const quoted = raw.match(/filename\s*=\s*"([^"]+)"/i);
  if (quoted) {
    candidate = quoted[1];
  } else {
    const plain = raw.match(/filename\s*=\s*([^;]+)/i);
    if (plain) candidate = plain[1].trim();
  }
  candidate = candidate.replace(/[\r\n]/g, "").split(/[\\/]/).pop()?.trim() || "";
  if (!candidate || candidate === "." || candidate === "..") {
    return fallback;
  }
  return candidate.endsWith(".stl") ? candidate : `${candidate}.stl`;
}

/** 参数输入框初始值（字符串，便于受控编辑）。 */
export function initialScultaParamValues(part) {
  const params = Array.isArray(part?.params) ? part.params : [];
  return Object.fromEntries(params.map((param) => [param.key, String(param.default ?? "")]));
}

/** 范围提示文案，如「3 ~ 12 段」。 */
export function formatScultaParamRange(param) {
  if (!param) return "";
  const low = param.min ?? "";
  const high = param.max ?? "";
  const unit = param.unit ? ` ${param.unit}` : "";
  return `${low} ~ ${high}${unit}`;
}

/**
 * 表单字符串 → API 数值负载。
 * 空串/非数值原样返回字符串，让后端统一给出明确的中文校验错误。
 */
export function collectScultaParams(part, values) {
  const params = Array.isArray(part?.params) ? part.params : [];
  const payload = {};
  for (const param of params) {
    const raw = values?.[param.key];
    if (raw === null || raw === undefined || String(raw).trim() === "") {
      payload[param.key] = "";
      continue;
    }
    const numeric = Number(raw);
    payload[param.key] = Number.isFinite(numeric) ? numeric : String(raw).trim();
  }
  return payload;
}

/** 字节数展示。 */
export function formatScultaBytes(size) {
  const n = Number(size);
  if (!Number.isFinite(n) || n < 0) return "—";
  if (n < 1024) return `${Math.round(n)} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}
