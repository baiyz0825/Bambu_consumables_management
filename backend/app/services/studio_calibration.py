"""Bambu Studio 校准结果写回服务（T7-4）。

职责边界：

- 只允许把**白名单字段**（喷嘴温度、流量系数、压力提前量）写入 Studio
  耗材预设，拒绝任意路径 / 任意键 / 越界数值；
- 写回前**强制备份**（复用 ``studio_sync.backup_preset``），备份失败或
  预设 JSON 损坏时中止，不留下半写文件；
- 写入采用临时文件 + ``os.replace`` 原子替换，并按预设路径加非阻塞锁，
  同预设并发写入直接返回 ``write_locked``（409）；
- 兼容 Studio 2.x 的真实预设形态（参数值为字符串数组）与早期/测试样本
  的标量形态：已有字段保持原有形态，缺失字段按 Studio 2.x 习惯写入
  ``[字符串]``；
- 写回后调用 ``studio_sync.record_app_write`` 刷新应用侧 mtime 基线，
  让外部改动检测继续生效。

数据库记录与两阶段确认由路由层 ``app.api.routers.studio`` 负责；本模块
保持同步、可单测，不依赖数据库会话。
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.core.file_lock import CrossProcessLock
from app.services import studio_sync
from app.services.studio_sync import StudioSyncError

#: 校准字段白名单（按前端表单展示顺序排列）
CALIBRATION_FIELDS: dict[str, dict[str, Any]] = {
    "nozzle_temperature": {
        "label": "喷嘴温度",
        "group": "temperature",
        "unit": "°C",
        "min": 150.0,
        "max": 350.0,
        "step": 1.0,
        "integer": True,
    },
    "nozzle_temperature_initial_layer": {
        "label": "首层喷嘴温度",
        "group": "temperature",
        "unit": "°C",
        "min": 150.0,
        "max": 350.0,
        "step": 1.0,
        "integer": True,
    },
    "nozzle_temperature_range_low": {
        "label": "喷嘴温度下限",
        "group": "temperature",
        "unit": "°C",
        "min": 150.0,
        "max": 350.0,
        "step": 1.0,
        "integer": True,
    },
    "nozzle_temperature_range_high": {
        "label": "喷嘴温度上限",
        "group": "temperature",
        "unit": "°C",
        "min": 150.0,
        "max": 350.0,
        "step": 1.0,
        "integer": True,
    },
    "filament_flow_ratio": {
        "label": "耗材流量系数",
        "group": "flow",
        "unit": "",
        "min": 0.5,
        "max": 1.5,
        "step": 0.001,
        "integer": False,
    },
    "pressure_advance": {
        "label": "压力提前量（PA）",
        "group": "pressure_advance",
        "unit": "",
        "min": 0.0,
        "max": 0.2,
        "step": 0.001,
        "integer": False,
    },
}

#: 校准类型 → 中文标签（``combined`` 允许一次写多组字段）
CALIBRATION_TYPE_LABELS: dict[str, str] = {
    "temperature": "温度",
    "flow": "流量",
    "pressure_advance": "压力提前",
    "combined": "组合",
    "other": "其他",
}

#: 校准写回仅支持耗材预设
SUPPORTED_CALIBRATION_CATEGORY = "filament"

#: 备注最大长度
MAX_NOTE_LENGTH = 500

#: mtime 比较容差（秒）：容忍 JSON 浮点往返误差，仍能识别 Studio 侧保存
MTIME_TOLERANCE_S = 1e-3

# ---------------------------------------------------------------------------
# 并发锁（进程内线程锁 + 跨进程 flock，T7-5）
# ---------------------------------------------------------------------------

_locks_guard = threading.Lock()
_preset_locks: dict[str, CrossProcessLock] = {}


def _write_lock_for(path: Path) -> CrossProcessLock:
    """按预设绝对路径取（必要时创建）跨进程写锁。"""
    key = str(path.resolve())
    with _locks_guard:
        lock = _preset_locks.get(key)
        if lock is None:
            lock = CrossProcessLock(f"studio_preset_write:{key}")
            _preset_locks[key] = lock
        return lock


@contextmanager
def preset_write_lock(
    category: str, name: str, *, config_dir: Path | None = None
) -> Iterator[Path]:
    """非阻塞获取某预设的写锁；已被占用时抛 ``write_locked``（API 409）。

    锁覆盖「读当前 JSON → 备份 → 原子写 → 登记基线」整段流程，跨进程
    共享同一锁文件（``APP_LOCK_DIR``）。
    """
    path = studio_sync.preset_target_path(category, name, config_dir=config_dir)
    lock = _write_lock_for(path)
    if not lock.acquire(blocking=False):
        raise StudioSyncError(
            "write_locked", f"预设「{path.stem}」正在写入中，请稍后重试"
        )
    try:
        yield path
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# 值解析 / 编码
# ---------------------------------------------------------------------------


def _require_filament_category(category: str) -> None:
    if category != SUPPORTED_CALIBRATION_CATEGORY:
        raise StudioSyncError(
            "invalid_category", "校准结果写回仅支持耗材预设（filament）"
        )


def scalar_from_preset_value(raw: Any) -> float | None:
    """把 Studio 预设字段值解析为标量数字（数组取第一项）。

    兼容真实 Studio 2.x 的字符串数组（``["0.98"]``）、字符串与数值形态；
    缺失 / 非法值返回 ``None``。
    """
    if raw is None:
        return None
    if isinstance(raw, list):
        if not raw:
            return None
        raw = raw[0]
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        number = float(raw)
        return number if math.isfinite(number) else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def extract_calibration_values(data: Mapping[str, Any]) -> dict[str, float | None]:
    """读取预设中所有白名单字段的当前标量值（缺失为 ``None``）。"""
    return {
        key: scalar_from_preset_value(data.get(key))
        for key in CALIBRATION_FIELDS
        if isinstance(data, Mapping)
    }


def format_number(value: float, integer: bool = False) -> str:
    """数值 → Studio 字符串形态：整数无小数点，小数最多保留 6 位并去尾零。"""
    number = float(value)
    if integer or number.is_integer():
        return str(int(number))
    text = f"{number:.6f}".rstrip("0").rstrip(".")
    if text in ("", "-0", "0") and number != 0:
        return repr(number)
    return text or "0"


def _encode_preset_value(existing: Any, value: float, meta: Mapping[str, Any]) -> Any:
    """按预设字段原有形态写入新值（保持数组长度 / 元素类型）。"""
    number: int | float = int(value) if meta["integer"] else float(value)
    formatted = format_number(value, bool(meta["integer"]))

    if isinstance(existing, list):
        if not existing:
            return [formatted]
        first = existing[0]
        if isinstance(first, str):
            return [formatted] * len(existing)
        if isinstance(first, (int, float)) and not isinstance(first, bool):
            numeric: int | float = (
                int(number) if (meta["integer"] or float(number).is_integer()) else float(number)
            )
            return [numeric] * len(existing)
        return [formatted] * len(existing)

    if isinstance(existing, str):
        return formatted
    if isinstance(existing, (int, float)) and not isinstance(existing, bool):
        if isinstance(existing, int) and (meta["integer"] or float(number).is_integer()):
            return int(number)
        return float(number)

    # 字段缺失 / 形态未知：Studio 2.x 耗材预设的参数为 [字符串]
    return [formatted]


def validate_calibration_values(values: Mapping[str, Any]) -> dict[str, float]:
    """校验并清洗校准值：非空、白名单字段、有限数字、范围 / 整数约束。"""
    if not isinstance(values, Mapping) or not values:
        raise StudioSyncError("invalid_calibration_value", "至少填写一个校准字段")

    cleaned: dict[str, float] = {}
    for key, raw in values.items():
        meta = CALIBRATION_FIELDS.get(key) if isinstance(key, str) else None
        if meta is None:
            raise StudioSyncError(
                "invalid_calibration_field", f"不支持的校准字段：{key}"
            )
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise StudioSyncError(
                "invalid_calibration_value", f"{meta['label']}必须是数字"
            )
        number = float(raw)
        if not math.isfinite(number):
            raise StudioSyncError(
                "invalid_calibration_value", f"{meta['label']}必须是有限数字"
            )
        if number < meta["min"] or number > meta["max"]:
            low = format_number(meta["min"], meta["integer"])
            high = format_number(meta["max"], meta["integer"])
            unit = f" {meta['unit']}" if meta["unit"] else ""
            raise StudioSyncError(
                "invalid_calibration_value",
                f"{meta['label']}需在 {low}–{high}{unit} 之间",
            )
        if meta["integer"] and not number.is_integer():
            raise StudioSyncError(
                "invalid_calibration_value", f"{meta['label']}必须是整数"
            )
        cleaned[key] = int(number) if meta["integer"] else number

    # 按白名单顺序输出，保证响应与确认码摘要稳定
    return {key: cleaned[key] for key in CALIBRATION_FIELDS if key in cleaned}


def resolve_calibration_type(
    calibration_type: str | None, values: Mapping[str, float]
) -> str:
    """校验 / 推断校准类型；单组字段可省略类型，跨组默认 ``combined``。"""
    groups = {CALIBRATION_FIELDS[key]["group"] for key in values}
    if calibration_type is None or not str(calibration_type).strip():
        return next(iter(groups)) if len(groups) == 1 else "combined"

    cleaned_type = str(calibration_type).strip()
    if cleaned_type not in CALIBRATION_TYPE_LABELS:
        valid = "、".join(CALIBRATION_TYPE_LABELS)
        raise StudioSyncError(
            "invalid_calibration_type",
            f"未知校准类型：{cleaned_type}（可用：{valid}）",
        )
    if cleaned_type in ("temperature", "flow", "pressure_advance"):
        mismatched = [
            key for key in values if CALIBRATION_FIELDS[key]["group"] != cleaned_type
        ]
        if mismatched:
            labels = "、".join(CALIBRATION_FIELDS[key]["label"] for key in mismatched)
            raise StudioSyncError(
                "invalid_calibration_type",
                f"校准类型「{CALIBRATION_TYPE_LABELS[cleaned_type]}」不包含字段：{labels}",
            )
    return cleaned_type


def normalize_note(note: Any) -> str | None:
    """备注清洗：去首尾空白，空串归一为 ``None``，超长 422。"""
    if note is None:
        return None
    if not isinstance(note, str):
        raise StudioSyncError("invalid_calibration_note", "备注必须是字符串")
    text = note.strip()
    if len(text) > MAX_NOTE_LENGTH:
        raise StudioSyncError(
            "invalid_calibration_note",
            f"备注过长（最多 {MAX_NOTE_LENGTH} 字符）",
        )
    return text or None


def build_preset_patch(
    data: Mapping[str, Any],
    values: Mapping[str, Any],
    *,
    calibration_type: str | None = None,
) -> dict[str, Any]:
    """计算写回补丁（不落盘）：返回新数据与 before / after / changes。"""
    if not isinstance(data, Mapping):
        raise StudioSyncError("invalid_preset", "预设文件结构异常（顶层应为对象）")

    cleaned = validate_calibration_values(values)
    resolved_type = resolve_calibration_type(calibration_type, cleaned)

    new_data = dict(data)
    before: dict[str, float | None] = {}
    after: dict[str, float] = {}
    changes: list[dict[str, Any]] = []
    for key, meta in CALIBRATION_FIELDS.items():
        if key not in cleaned:
            continue
        existing = data.get(key)
        before_value = scalar_from_preset_value(existing)
        new_value = cleaned[key]
        new_data[key] = _encode_preset_value(existing, new_value, meta)
        before[key] = before_value
        after[key] = new_value
        changes.append(
            {
                "field": key,
                "label": meta["label"],
                "unit": meta["unit"],
                "before": before_value,
                "after": new_value,
            }
        )

    return {
        "calibration_type": resolved_type,
        "values": cleaned,
        "before": before,
        "after": after,
        "changes": changes,
        "data": new_data,
    }


def format_change_value(field: str, value: float | None) -> str:
    """单字段展示：``—`` 或带单位数值。"""
    if value is None:
        return "—"
    meta = CALIBRATION_FIELDS[field]
    text = format_number(value, bool(meta["integer"]))
    return f"{text} {meta['unit']}" if meta["unit"] else text


def format_changes_text(changes: list[dict[str, Any]]) -> str:
    """确认弹窗用的一行变更摘要：``标签：旧值 → 新值；…``。"""
    parts = []
    for change in changes:
        field = change["field"]
        before = format_change_value(field, change.get("before"))
        after = format_change_value(field, change.get("after"))
        parts.append(f"{change['label']}：{before} → {after}")
    return "；".join(parts)


# ---------------------------------------------------------------------------
# 读取 / 原子写入
# ---------------------------------------------------------------------------


def _read_preset_json(path: Path) -> dict[str, Any]:
    """读取预设 JSON：IO 失败 → ``io_failed``，坏 JSON / 非对象 → ``invalid_preset``。"""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise StudioSyncError("io_failed", f"读取预设文件失败：{path.name}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise StudioSyncError(
            "invalid_preset", f"预设文件不是有效的 JSON：{path.name}（{exc}）"
        ) from exc
    if not isinstance(data, dict):
        raise StudioSyncError(
            "invalid_preset", f"预设文件结构异常（顶层应为对象）：{path.name}"
        )
    return data


def _check_expected_mtime(path: Path, expected_mtime: float | None) -> None:
    """乐观并发校验：调用方看到后预设又被改动则 409。"""
    if expected_mtime is None:
        return
    try:
        current = path.stat().st_mtime
    except OSError as exc:
        raise StudioSyncError("io_failed", f"读取预设状态失败：{path.name}") from exc
    if abs(current - float(expected_mtime)) > MTIME_TOLERANCE_S:
        raise StudioSyncError(
            "preset_conflict", f"预设「{path.stem}」已被修改（可能在 Studio 中保存），请刷新后重试"
        )


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    """临时文件 + fsync + ``os.replace`` 原子写；失败清理临时文件。"""
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
    except OSError as exc:
        raise StudioSyncError("io_failed", f"写入预设失败：{path.name}（{exc}）") from exc

    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise StudioSyncError("io_failed", f"写入预设失败：{path.name}（{exc}）") from exc


# ---------------------------------------------------------------------------
# 预检 / 写回 / 回滚
# ---------------------------------------------------------------------------


def preview_calibration_write(
    category: str,
    name: str,
    values: Mapping[str, Any],
    *,
    calibration_type: str | None = None,
    expected_mtime: float | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """写回前预检（不备份、不修改文件），供两阶段确认首调返回影响说明。"""
    _require_filament_category(category)
    cleaned = validate_calibration_values(values)
    resolved_type = resolve_calibration_type(calibration_type, cleaned)
    path = studio_sync.preset_target_path(category, name, config_dir=config_dir)
    if not path.is_file():
        raise StudioSyncError("preset_not_found", f"预设不存在：{category}/{path.stem}")
    _check_expected_mtime(path, expected_mtime)
    data = _read_preset_json(path)
    patch = build_preset_patch(data, cleaned, calibration_type=resolved_type)
    try:
        current_mtime = path.stat().st_mtime
    except OSError:
        current_mtime = 0.0
    return {
        "category": category,
        "name": path.stem,
        "preset_file": path.name,
        "calibration_type": patch["calibration_type"],
        "values": patch["values"],
        "before": patch["before"],
        "after": patch["after"],
        "changes": patch["changes"],
        "preset_mtime": current_mtime,
    }


def write_calibration(
    category: str,
    name: str,
    values: Mapping[str, Any],
    *,
    calibration_type: str | None = None,
    note: Any = None,
    expected_mtime: float | None = None,
    config_dir: Path | None = None,
    keep: int | None = None,
) -> dict[str, Any]:
    """校验 → 加锁 → 读 JSON → 强制备份 → 原子写回 → 登记应用侧基线。"""
    _require_filament_category(category)
    cleaned = validate_calibration_values(values)
    resolved_type = resolve_calibration_type(calibration_type, cleaned)
    clean_note = normalize_note(note)

    with preset_write_lock(category, name, config_dir=config_dir) as path:
        if not path.is_file():
            raise StudioSyncError("preset_not_found", f"预设不存在：{category}/{path.stem}")
        _check_expected_mtime(path, expected_mtime)
        data = _read_preset_json(path)
        patch = build_preset_patch(data, cleaned, calibration_type=resolved_type)

        # 强制备份：失败直接抛错，绝不继续写文件
        backup = studio_sync.backup_preset(
            category, path.stem, config_dir=config_dir, keep=keep
        )

        _atomic_write_json(path, patch["data"])
        known_mtime = studio_sync.record_app_write(path)

    return {
        "category": category,
        "name": path.stem,
        "preset_file": path.name,
        "calibration_type": patch["calibration_type"],
        "values": patch["values"],
        "before": patch["before"],
        "after": patch["after"],
        "changes": patch["changes"],
        "backup_file": backup["backup_file"],
        "backup_dir": backup["backup_dir"],
        "preset_mtime": known_mtime,
        "note": clean_note,
        "rollback_hint": (
            f"可在校准记录中回滚，或使用备份 {backup['backup_file']} 恢复；"
            "Studio 需重新加载预设后生效。"
        ),
    }


def rollback_calibration(
    category: str,
    name: str,
    backup_file: str,
    *,
    config_dir: Path | None = None,
    keep: int | None = None,
) -> dict[str, Any]:
    """从备份回滚一次校准写回（写前自动快照，写后登记基线）。"""
    _require_filament_category(category)
    with preset_write_lock(category, name, config_dir=config_dir):
        result = studio_sync.restore_preset(
            category, name, backup_file, config_dir=config_dir, keep=keep
        )
    return result
