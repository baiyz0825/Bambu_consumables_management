"""Sculta 参数化可打印件按需生成（T7-3）。

设计边界：

1. **固定模板 + 数值白名单**：用户只能提交内置件 id 与数值参数；后端校验
   类型/范围后把数值填入仓库内固定 ``.pipe`` 模板，不接受任意脚本或参数名。
2. **外部 CLI**：优先 ``SCULTA_CLI``，其次本机 ``tools/sculta`` 下的
   ``sculta-3d@0.4.7``，最后 ``PATH``。容器镜像默认不内置 Node/Sculta，
   找不到时返回明确错误；静态预生成 STL 不受影响。
3. **临时目录 + 回读校验**：每次生成写入独立临时目录，校验二进制 STL
   （头、三角数、长度、有限坐标、落床）后作为响应字节返回，不覆盖
   ``frontend/public/parts/`` 静态产物。超时/失败/结束时都会清理临时目录。
4. **资源上限**：单次 CLI 默认超时 20s（``SCULTA_PART_TIMEOUT_S``），
   进程内并发上限默认 2（``SCULTA_PART_MAX_CONCURRENCY``），STL 上限 5MB。
5. **许可**：Sculta 是 GPL-3.0-or-later 外部工具，本服务只通过子进程调用，
   不导入、不打包其代码；需要动态生成的部署方自行提供兼容的 CLI。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CLI_ENV = "SCULTA_CLI"
TIMEOUT_ENV = "SCULTA_PART_TIMEOUT_S"
CONCURRENCY_ENV = "SCULTA_PART_MAX_CONCURRENCY"

DEFAULT_TIMEOUT_S = 20.0
DEFAULT_MAX_CONCURRENCY = 2
MAX_STL_BYTES = 5 * 1024 * 1024
MAX_PARAMS = 32
_OUTPUT_TAIL_LIMIT = 1000

CLI_NOT_FOUND_MESSAGE = (
    "未找到 Sculta CLI：本机请执行 `cd tools/sculta && npm ci`，"
    f"或通过 {CLI_ENV} 指定可执行文件；容器默认仅提供静态 STL"
)

_DEFINITIONS_PATH = Path(__file__).resolve().parents[1] / "resources" / "sculta_parts.json"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_CLI = _REPO_ROOT / "tools" / "sculta" / "node_modules" / ".bin" / "sculta"
_PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z_][a-zA-Z0-9_]*)\}\}")
_VERSION_RE = re.compile(r"sculta\s+([0-9][0-9A-Za-z._-]*)", re.IGNORECASE)

_BOUNDARIES = (
    "本机开发默认使用仓库内 tools/sculta/node_modules/.bin/sculta；"
    f"容器或生产环境需显式提供 {CLI_ENV}，否则只可下载静态预生成 STL。",
    "动态生成只写入独立临时目录并通过 HTTP 响应返回，不修改 frontend/public/parts 下的静态产物。",
    "Sculta 0.4.7 以 GPL-3.0-or-later 分发，后端仅以子进程方式调用外部 CLI，不导入其代码。",
    "生成结果仍需经 Bambu Studio 切片与实际打印验证；本接口不替代切片器。",
)


class ScultaPartError(Exception):
    """可预期的生成失败，API 层按 ``reason`` 映射 HTTP 状态码。"""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@lru_cache(maxsize=1)
def _load_catalog() -> dict[str, Any]:
    """读取并校验内置件定义（一次性加载）。"""
    try:
        data = json.loads(_DEFINITIONS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Sculta 零件定义读取失败：{exc}") from exc
    parts = data.get("parts")
    if not isinstance(parts, list) or not parts:
        raise RuntimeError("Sculta 零件定义为空")
    for part in parts:
        part_id = part.get("id")
        params = part.get("params")
        template = part.get("template")
        if not isinstance(part_id, str) or not part_id or not isinstance(template, str):
            raise RuntimeError("Sculta 零件定义缺少 id/template")
        if not isinstance(params, list) or not params:
            raise RuntimeError(f"Sculta 零件 {part_id} 缺少参数定义")
        keys = {param.get("key") for param in params}
        if None in keys or len(keys) != len(params):
            raise RuntimeError(f"Sculta 零件 {part_id} 参数 key 重复或为空")
        placeholders = set(_PLACEHOLDER_RE.findall(template))
        unknown = placeholders - keys
        if unknown:
            raise RuntimeError(f"Sculta 零件 {part_id} 模板引用未登记参数：{sorted(unknown)}")
        for param in params:
            for field in ("key", "label", "type", "default", "min", "max", "step"):
                if field not in param:
                    raise RuntimeError(f"Sculta 零件 {part_id} 参数缺少 {field}")
            if param["type"] not in ("int", "float"):
                raise RuntimeError(f"Sculta 零件 {part_id} 参数类型非法：{param['type']}")
            if float(param["min"]) > float(param["max"]):
                raise RuntimeError(f"Sculta 零件 {part_id} 参数范围反向：{param['key']}")
            if not float(param["min"]) <= float(param["default"]) <= float(param["max"]):
                raise RuntimeError(f"Sculta 零件 {part_id} 默认值越界：{param['key']}")
    return data


def _parts_by_id() -> dict[str, dict[str, Any]]:
    return {part["id"]: part for part in _load_catalog()["parts"]}


def _public_part(part: dict[str, Any]) -> dict[str, Any]:
    """对外暴露的零件定义（去掉内部模板）。"""
    return {
        "id": part["id"],
        "name": part["name"],
        "description": part.get("description", ""),
        "params": [
            {
                "key": param["key"],
                "label": param["label"],
                "type": param["type"],
                "default": param["default"],
                "min": param["min"],
                "max": param["max"],
                "step": param["step"],
                "unit": param.get("unit", ""),
                "description": param.get("description", ""),
            }
            for param in part["params"]
        ],
    }


def _format_number(value: int | float, param_type: str) -> str:
    if param_type == "int":
        return str(int(value))
    rounded = round(float(value), 4)
    text = f"{rounded:.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _validate_part_params(
    part: dict[str, Any], raw_params: dict[str, Any] | None
) -> dict[str, int | float]:
    """严格校验参数名/类型/范围，返回仅含已登记键的规范化值。"""
    if raw_params is None:
        raw_params = {}
    if not isinstance(raw_params, dict):
        raise ScultaPartError("invalid_params", "params 必须是对象")
    if len(raw_params) > MAX_PARAMS:
        raise ScultaPartError("invalid_params", f"参数数量超过上限 {MAX_PARAMS}")

    known = {param["key"] for param in part["params"]}
    unknown = sorted(set(raw_params) - known)
    if unknown:
        raise ScultaPartError("invalid_params", f"未知参数：{', '.join(unknown)}")

    normalized: dict[str, int | float] = {}
    for param in part["params"]:
        key = param["key"]
        label = param["label"]
        value = raw_params.get(key, param["default"])
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ScultaPartError("invalid_params", f"{label}（{key}）必须是数值")
        number = float(value)
        if not math.isfinite(number):
            raise ScultaPartError("invalid_params", f"{label}（{key}）必须是有限数值")
        if param["type"] == "int":
            if isinstance(value, float) and not value.is_integer():
                raise ScultaPartError("invalid_params", f"{label}（{key}）必须是整数")
            coerced: int | float = int(number)
        else:
            coerced = round(number, 4)
        low = float(param["min"])
        high = float(param["max"])
        if coerced < low or coerced > high:
            raise ScultaPartError(
                "invalid_params",
                f"{label}（{key}）超出范围：{param['min']} ~ {param['max']}"
                + (f" {param['unit']}" if param.get("unit") else ""),
            )
        normalized[key] = coerced
    return normalized


def render_script(
    part_id: str, raw_params: dict[str, Any] | None = None
) -> tuple[str, dict[str, int | float], dict[str, Any]]:
    """校验参数并渲染固定模板（纯函数，不执行 CLI）。"""
    part = _parts_by_id().get(part_id)
    if part is None:
        raise ScultaPartError("part_not_found", f"未登记的可打印件：{part_id}")
    normalized = _validate_part_params(part, raw_params)
    types = {param["key"]: param["type"] for param in part["params"]}
    script = _PLACEHOLDER_RE.sub(
        lambda match: _format_number(normalized[match.group(1)], types[match.group(1)]),
        part["template"],
    )
    if "{{" in script or "}}" in script:
        raise RuntimeError(f"Sculta 模板占位符未完全替换：{part_id}")
    return script, normalized, part


def find_cli() -> Path:
    """定位外部 Sculta CLI：环境变量 → 仓库默认 → PATH。"""
    explicit = os.environ.get(CLI_ENV, "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file():
            return path
        raise ScultaPartError(
            "cli_not_found", f"{CLI_ENV} 指定的路径不存在：{explicit}"
        )
    if _DEFAULT_CLI.is_file():
        return _DEFAULT_CLI
    which = shutil.which("sculta")
    if which:
        return Path(which)
    raise ScultaPartError("cli_not_found", CLI_NOT_FOUND_MESSAGE)


def cli_version(path: Path, timeout_s: float = 5.0) -> str | None:
    """读取 Sculta 版本号；失败返回 ``None``（不阻塞状态接口）。"""
    try:
        result = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Sculta CLI 版本探测失败：%s", exc)
        return None
    if result.returncode != 0:
        return None
    match = _VERSION_RE.search(result.stdout or result.stderr or "")
    return match.group(1) if match else None


def _timeout_seconds() -> float:
    raw = os.environ.get(TIMEOUT_ENV, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_TIMEOUT_S
    except ValueError:
        return DEFAULT_TIMEOUT_S
    return value if value > 0 else DEFAULT_TIMEOUT_S


def _max_concurrency() -> int:
    raw = os.environ.get(CONCURRENCY_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_CONCURRENCY
    except ValueError:
        return DEFAULT_MAX_CONCURRENCY
    return max(1, min(8, value))


_GENERATE_SLOTS = threading.BoundedSemaphore(_max_concurrency())


def _truncate(text: str | None) -> str:
    if not text:
        return ""
    value = text.strip()
    return value[-_OUTPUT_TAIL_LIMIT:] if len(value) > _OUTPUT_TAIL_LIMIT else value


def validate_stl_bytes(data: bytes, *, max_bytes: int = MAX_STL_BYTES) -> dict[str, Any]:
    """回读校验 Sculta 导出的二进制 STL，拒绝空壳/截断/非法浮点/离床。"""
    size = len(data)
    if size < 84:
        raise ScultaPartError("output_invalid", "生成结果不是完整二进制 STL（不足 84 字节）")
    if size > max_bytes:
        raise ScultaPartError(
            "output_invalid",
            f"生成 STL 超过大小上限（{size} > {max_bytes} 字节）",
        )
    if data[:6] != b"sculta":
        raise ScultaPartError("output_invalid", "生成结果不是 Sculta 导出的二进制 STL")
    triangles = struct.unpack_from("<I", data, 80)[0]
    if triangles <= 0:
        raise ScultaPartError("output_invalid", "生成 STL 没有三角面")
    expected = 84 + 50 * triangles
    if size != expected:
        raise ScultaPartError("output_invalid", "生成 STL 长度与三角数不一致（文件可能截断）")

    x_min = y_min = z_min = math.inf
    x_max = y_max = z_max = -math.inf
    payload = memoryview(data)[84:]
    for record in struct.iter_unpack("<12fH", payload):
        floats = record[:12]
        if not all(math.isfinite(value) for value in floats):
            raise ScultaPartError("output_invalid", "生成 STL 含非有限坐标/法向量")
        for offset in (3, 6, 9):
            x = floats[offset]
            y = floats[offset + 1]
            z = floats[offset + 2]
            x_min = min(x_min, x)
            x_max = max(x_max, x)
            y_min = min(y_min, y)
            y_max = max(y_max, y)
            z_min = min(z_min, z)
            z_max = max(z_max, z)
    if z_min < -0.01:
        raise ScultaPartError(
            "output_invalid", f"生成 STL 低于床面（z_min={z_min:.3f} mm）"
        )
    return {
        "triangles": triangles,
        "size": size,
        "bbox_min": [round(x_min, 3), round(y_min, 3), round(z_min, 3)],
        "bbox_max": [round(x_max, 3), round(y_max, 3), round(z_max, 3)],
    }


def generate_part(
    part_id: str,
    raw_params: dict[str, Any] | None = None,
    *,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """按需生成一个 STL，返回字节与回读元数据（不写静态产物目录）。"""
    script, normalized, part = render_script(part_id, raw_params)
    cli = find_cli()
    timeout = float(timeout_s) if timeout_s and timeout_s > 0 else _timeout_seconds()

    if not _GENERATE_SLOTS.acquire(blocking=False):
        raise ScultaPartError(
            "busy",
            f"当前并发生成已达上限（{_max_concurrency()}），请稍后重试",
        )
    work_dir: Path | None = None
    try:
        work_dir = Path(tempfile.mkdtemp(prefix="sculta-part-"))
        output = work_dir / f"{part['id']}.stl"
        started = time.monotonic()
        try:
            result = subprocess.run(
                [
                    str(cli),
                    "eval",
                    "--strict",
                    "--scene",
                    "--out",
                    str(output),
                    "-",
                ],
                input=script,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise ScultaPartError(
                "timeout", f"Sculta 生成超时（>{timeout:.1f}s），已强制终止 CLI 进程"
            ) from exc
        except OSError as exc:
            raise ScultaPartError("failed", f"启动 Sculta CLI 失败：{exc}") from exc
        elapsed = round(time.monotonic() - started, 3)

        if result.returncode != 0:
            detail = " | ".join(
                item
                for item in (_truncate(result.stderr), _truncate(result.stdout))
                if item
            )
            message = f"Sculta 生成失败（退出码 {result.returncode}）"
            if detail:
                message = f"{message}：{detail}"
            raise ScultaPartError("failed", message)
        if not output.is_file():
            raise ScultaPartError("output_missing", "Sculta 已结束但未找到输出 STL")

        try:
            data = output.read_bytes()
        except OSError as exc:
            raise ScultaPartError("output_invalid", f"读取生成 STL 失败：{exc}") from exc
        info = validate_stl_bytes(data)
        logger.info(
            "Sculta 生成完成：part=%s tris=%s size=%s elapsed=%.3fs",
            part["id"],
            info["triangles"],
            info["size"],
            elapsed,
        )
        return {
            "data": data,
            "filename": f"{part['id']}-custom.stl",
            "part_id": part["id"],
            "part_name": part["name"],
            "params": normalized,
            "elapsed_s": elapsed,
            **info,
        }
    finally:
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
        _GENERATE_SLOTS.release()


def catalog_payload() -> dict[str, Any]:
    """前端参数表单与状态展示所需的公开元数据。"""
    catalog = _load_catalog()
    try:
        cli = find_cli()
    except ScultaPartError as exc:
        available = False
        version = None
        message = exc.message
    else:
        available = True
        version = cli_version(cli)
        message = (
            f"Sculta CLI 就绪（{version}）"
            if version
            else "Sculta CLI 就绪（版本未知）"
        )
    return {
        "available": available,
        "version": version,
        "message": message,
        "tool": catalog.get("tool", {}),
        "runtime": {
            "mode": "external-cli",
            "cli_env": CLI_ENV,
            "timeout_env": TIMEOUT_ENV,
            "concurrency_env": CONCURRENCY_ENV,
            "default_timeout_s": DEFAULT_TIMEOUT_S,
            "max_concurrency": _max_concurrency(),
            "max_stl_bytes": MAX_STL_BYTES,
        },
        "boundaries": list(_BOUNDARIES),
        "parts": [_public_part(part) for part in catalog["parts"]],
    }
