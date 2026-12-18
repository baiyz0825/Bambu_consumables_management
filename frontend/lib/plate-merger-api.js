import { ApiError, apiBaseUrl, fetchJson } from "./api";

/**
 * 合盘模块（backend: app/api/routers/plate_merger.py）的客户端封装。
 *
 * 约定：所有输入文件必须先通过 `upload3mf` 上传，拿到服务端返回的 `path`
 * 后再传给 analyze / merge / probe —— 后端只接受上传目录内的路径。
 */

const PM = "/plate-merger";

/** 三档换盘码预设 */
export function listPresets() {
  return fetchJson(`${PM}/presets`);
}

/** 渲染指定预设的换盘 G-code 与时长估算 */
export function renderPreset(presetId) {
  return fetchJson(`${PM}/presets/${encodeURIComponent(presetId)}/render`, { method: "POST" });
}

/** 预设的可编辑参数清单（含当前值与类型） */
export function getPresetParams(presetId) {
  return fetchJson(`${PM}/presets/${encodeURIComponent(presetId)}/params`);
}

/** 上传 3MF，返回 { path, name, size } */
export async function upload3mf(file, { timeoutMs = 300000 } = {}) {
  const form = new FormData();
  form.append("file", file);

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${apiBaseUrl()}${PM}/upload`, {
      method: "POST",
      body: form,
      signal: controller.signal
    });
    if (!res.ok) {
      let detail = null;
      try {
        detail = (await res.json())?.detail ?? null;
      } catch {
        detail = null;
      }
      throw new ApiError(
        typeof detail === "string" ? detail : `上传失败（${res.status}）`,
        { status: res.status, detail }
      );
    }
    return await res.json();
  } catch (err) {
    if (err?.name === "AbortError") {
      throw new ApiError("上传超时，请检查网络或文件大小", { status: 0 });
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

/**
 * 统计盘数 / 时长 / 耗材。
 * @param {{path: string, plate: number}[]} items
 */
export function analyze(items) {
  return fetchJson(`${PM}/analyze`, {
    method: "POST",
    body: JSON.stringify({ items })
  });
}

/**
 * 执行合盘。
 * @param {object} payload 见后端 MergeIn
 */
export function merge(payload) {
  return fetchJson(`${PM}/merge`, {
    method: "POST",
    body: JSON.stringify(payload),
    timeoutMs: 180000
  });
}

/** 已生成的产物列表（按时间倒序） */
export function listOutputs() {
  return fetchJson(`${PM}/outputs`);
}

/** 删除产物 */
export function deleteOutput(name) {
  return fetchJson(`${PM}/outputs/${encodeURIComponent(name)}`, { method: "DELETE" });
}

/** 产物的直链（可用于 <a download> 或 window.open） */
export function outputDownloadUrl(name) {
  return `${apiBaseUrl()}${PM}/download/${encodeURIComponent(name)}`;
}

/** 触发浏览器下载 */
export function downloadOutput(name) {
  if (typeof window === "undefined") return;
  const a = document.createElement("a");
  a.href = outputDownloadUrl(name);
  a.download = name;
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

/**
 * 合盘产物记录（可按打印机过滤）。
 * @param {{printerId?: string|null, kind?: string|null, limit?: number}} options
 *   kind（T2-5）：`merged`=合盘产物 / `source_3mf`=普通单盘 3MF；缺省返回全部。
 */
export function listArtifacts({ printerId = null, kind = null, limit = 20 } = {}) {
  const query = new URLSearchParams({ limit: String(limit) });
  if (printerId) query.set("printer_id", printerId);
  if (kind) query.set("kind", kind);
  return fetchJson(`${PM}/artifacts?${query.toString()}`);
}

/**
 * 上传并登记普通单盘切片 3MF（kind=source_3mf，数字孪生 T2-5）。
 * 后端立即解析层索引校验是合法 Bambu 3MF（失败 422），返回产物记录
 * （含 layer_count / layers_url / geometry_url）。
 * `onProgress(0~100)` 为上传进度：需要监听上传字节，只能用 XHR（fetch 做不到）。
 */
export function registerSource3mf(file, { timeoutMs = 300000, onProgress = null } = {}) {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    form.append("file", file);

    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${apiBaseUrl()}${PM}/artifacts`);
    xhr.timeout = timeoutMs;
    xhr.responseType = "json";

    if (onProgress) {
      xhr.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable) {
          onProgress(Math.min(100, Math.round((event.loaded / event.total) * 100)));
        }
      });
    }

    xhr.addEventListener("load", () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(xhr.response);
        return;
      }
      const detail = xhr.response?.detail ?? null;
      reject(
        new ApiError(
          typeof detail === "string" ? detail : `登记失败（${xhr.status}）`,
          { status: xhr.status, detail }
        )
      );
    });
    xhr.addEventListener("error", () => {
      reject(new ApiError("上传失败，请检查网络", { status: 0 }));
    });
    xhr.addEventListener("timeout", () => {
      reject(new ApiError("上传超时，请检查网络或文件大小", { status: 0 }));
    });

    xhr.send(form);
  });
}

/**
 * 当前打印任务与合盘产物的绑定（数字孪生 T2-4）。
 * 后端按实时状态的 `gcode_file` / `subtask_name` 精确匹配产物。
 * 返回 `{ matched, artifact_id, match_basis, confidence, artifact, plate_count,
 * layers_url, geometry_url, gcode_file, subtask_name, state, reason }`；
 * 未匹配时 `matched=false` 且 `reason` 说明原因；打印机不存在时 404。
 */
export function getPrinterJobLayers(printerId) {
  return fetchJson(`/realtime/printers/${encodeURIComponent(printerId)}/job-layers`, {
    timeoutMs: 15000
  });
}

/**
 * 产物的逐层索引，供数字孪生推算喷嘴位置。
 * 返回 `{ count, bbox, out_of_bounds, layers: [[z, xMin, xMax, yMin, yMax], ...] }`
 */
export function getArtifactLayers(artifactId) {
  return fetchJson(`${PM}/artifacts/${encodeURIComponent(artifactId)}/layers`, {
    timeoutMs: 60000
  });
}

/**
 * 产物的真实打印件几何（数字孪生 T3-2）。
 * 返回 `{ artifact_id, schema_version, bounds, truncated, filaments: [{slot, color}],
 * objects: [{object_id, name, filament_index, transform, vertices, triangles}] }`。
 * maxTriangles 默认与后端一致（200000）；超大 mesh 超限时后端截断并置 truncated。
 */
export function getArtifactGeometry(artifactId, { maxTriangles = 200000 } = {}) {
  const query = new URLSearchParams({ max_triangles: String(maxTriangles) });
  return fetchJson(
    `${PM}/artifacts/${encodeURIComponent(artifactId)}/geometry?${query.toString()}`,
    { timeoutMs: 60000 }
  );
}

/**
 * 产物的打印前风险检查（数字孪生 T4-4，启发式，仅供参考）。
 * 返回 `{ artifact_id, kind, schema_version, file_name, note, build_volume,
 * plate_count, plates: [{plate_index, plate_name, object_ids, checks: [...]}],
 * summary: {ok, info, warning, error} }`。
 * check 结构：`{ code, severity: "ok"|"info"|"warning"|"error", title, message, detail }`。
 * 解析失败（非 3MF / 损坏）后端返回 422。
 */
export function getArtifactChecks(artifactId) {
  return fetchJson(`${PM}/artifacts/${encodeURIComponent(artifactId)}/checks`, {
    timeoutMs: 60000
  });
}

/**
 * Bambu Studio CLI 切片可用性（数字孪生 T4-5b，无副作用）。
 * 返回 `{ available, path, version, message }`；不可用时 message 为中文安装提示。
 */
export function getSlicerStatus() {
  return fetchJson(`${PM}/slicer/status`, { timeoutMs: 30000 });
}

/**
 * 对已登记产物用本机 Bambu Studio CLI 切指定盘（数字孪生 T4-5b，同步等待）。
 * 返回 `{ artifact_id, plate, elapsed_s, slicer_version, output, output_size,
 * plate_summary: {index, prediction_s, total_time_s, weight_g, layer_count,
 * filament_changes, filaments: [...], warnings: [...]}, stdout, stderr,
 * registered, registered_artifact? }`。
 * CLI 未找到 → 503；切片失败/超时 → 502；已有切片任务进行中 → 409。
 */
export function sliceArtifact(artifactId, { plate = null, register = false, timeoutMs = 660000 } = {}) {
  const query = new URLSearchParams();
  if (plate) query.set("plate", String(plate));
  if (register) query.set("register", "true");
  const qs = query.toString();
  return fetchJson(
    `${PM}/artifacts/${encodeURIComponent(artifactId)}/slice${qs ? `?${qs}` : ""}`,
    {
      method: "POST",
      timeoutMs
    }
  );
}

/** 版本指纹探测 */
export function probe(path) {
  return fetchJson(`${PM}/probe`, {
    method: "POST",
    body: JSON.stringify({ path })
  });
}

/** 两份切片的指纹差异 */
export function probeDiff(base, current) {
  return fetchJson(`${PM}/probe/diff`, {
    method: "POST",
    body: JSON.stringify({ base, current })
  });
}

/**
 * 生成不加热、不耗料的换盘测试文件。
 * templatePath 省略时后端用内置最小模板（无需先上传文件）。
 * extra 可带 `printer_id`（跟随该打印机当前槽位取耗材）或 `filament_type`（手动指定）。
 */
export function makeTestFile(
  templatePath,
  cycles = 1,
  preset = "builtin:a1-conservative",
  waitS = 5,
  extra = {}
) {
  const body = { cycles, preset, wait_s: waitS, ...extra };
  if (templatePath) body.template = templatePath;
  return fetchJson(`${PM}/test-file`, {
    method: "POST",
    body: JSON.stringify(body),
    timeoutMs: 120000
  });
}

/**
 * 自动分盘排产。
 * @param {{name: string, minutes: number, filament?: string[]}[]} jobs
 */
export function planPlates(jobs, { maxMinutes = null, maxPlates = 9 } = {}) {
  return fetchJson(`${PM}/plan`, {
    method: "POST",
    body: JSON.stringify({ jobs, max_minutes: maxMinutes, max_plates: maxPlates })
  });
}

/** 上传 + 下发打印 */
export function dispatch(payload) {
  return fetchJson(`${PM}/dispatch`, {
    method: "POST",
    body: JSON.stringify(payload),
    timeoutMs: 150000
  });
}

/** 把秒格式化为「x小时y分」 */
export function formatDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const h = Math.floor(total / 3600);
  const m = Math.round((total % 3600) / 60);
  if (h > 0) return `${h} 小时 ${m} 分`;
  return `${m} 分`;
}

/** 字节格式化 */
export function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}
