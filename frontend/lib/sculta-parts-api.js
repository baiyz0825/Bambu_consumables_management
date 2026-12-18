import { ApiError, apiBaseUrl, fetchJson } from "./api";
import { parseContentDispositionFilename } from "./sculta-generation";

/**
 * Sculta 参数化可打印件 API（backend: app/api/routers/sculta_parts.py）。
 *
 * - listScultaParts：CLI 可用性、运行边界、可调参数定义；
 * - generateScultaPart：按参数生成 STL 并返回 Blob；
 *   失败时把后端 detail 转成 ApiError，前端直接展示中文原因。
 */

export function listScultaParts({ timeoutMs = 15000 } = {}) {
  return fetchJson("/sculta/parts", { timeoutMs });
}

async function readErrorDetail(res) {
  try {
    const ct = res.headers?.get?.("content-type") || "";
    if (ct.includes("application/json")) {
      const body = await res.json();
      return { detail: body?.detail ?? null, raw: body };
    }
    const text = await res.text();
    return { detail: text || null, raw: text };
  } catch {
    return { detail: null, raw: null };
  }
}

export async function generateScultaPart(
  partId,
  params,
  { timeoutMs = 30000 } = {}
) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${apiBaseUrl()}/sculta/parts/generate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ part_id: partId, params: params || {} }),
      signal: controller.signal,
      cache: "no-store"
    });
    if (!res.ok) {
      const { detail, raw } = await readErrorDetail(res);
      const message =
        typeof detail === "string"
          ? detail
          : detail && typeof detail === "object" && typeof detail.message === "string"
            ? detail.message
            : `生成失败（${res.status}）`;
      throw new ApiError(message, { status: res.status, detail, raw });
    }

    const blob = await res.blob();
    const triangles = Number(res.headers?.get?.("X-Sculta-Triangles"));
    const size = Number(res.headers?.get?.("X-Sculta-Size"));
    const elapsed = Number(res.headers?.get?.("X-Sculta-Elapsed"));
    return {
      blob,
      filename: parseContentDispositionFilename(
        res.headers?.get?.("Content-Disposition"),
        `${partId}-custom.stl`
      ),
      triangles: Number.isFinite(triangles) && triangles > 0 ? triangles : null,
      size: Number.isFinite(size) && size > 0 ? size : blob.size,
      elapsedS: Number.isFinite(elapsed) && elapsed >= 0 ? elapsed : null
    };
  } catch (err) {
    if (err?.name === "AbortError") {
      throw new ApiError("生成超时，请检查 Sculta CLI 或稍后重试", { status: 0 });
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}
