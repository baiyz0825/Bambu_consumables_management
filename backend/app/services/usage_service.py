"""精确耗材用量服务（T2-3）。

用量数据有两级来源，输出统一带 ``source: exact | estimated``：

1. **exact** —— 3MF 包内的 ``Metadata/slice_info.config`` 与
   ``Metadata/plate_N.gcode`` 头部（切片器计算值，经 T2-1 的
   :mod:`app.threemf` 只读解析提取）。字段：per-filament
   ``used_g`` / ``used_m``、盘级 ``weight`` / ``prediction`` /
   ``pause_count``、G-code 头部的总时长 / 层数 / 总重量。
2. **estimated** —— collector 的 ``collector/gcode_estimator.py``
   按 3MF 文件名匹配打印机上的 ``.gcode.3mf``、解析 G-code 注释估算，
   **只作兜底**（MQTT 上报或精确元数据缺失时才走它）。

本模块只负责 exact 侧的提取、结构化与来源推断；estimated 侧
保留在 collector，见 :mod:`collector.gcode_estimator`（已标注为兜底）。
"""

from __future__ import annotations

import math
import zipfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from app.threemf import parse_gcode_header
from app.threemf.errors import ThreeMFParseError
from app.threemf.parser import parse_slice_infos

#: 统一来源标记：切片元数据给出的精确值
SOURCE_EXACT = "exact"
#: 统一来源标记：文件名匹配估算（collector 兜底路径）
SOURCE_ESTIMATED = "estimated"

#: 消费记录来源：合盘 / 单盘 3MF 内的精确切片用量
SOURCE_SLICE_EXACT = "slice_exact_used_g"
#: 取消任务按进度折算后的精确切片用量
SOURCE_SLICE_EXACT_CANCEL = "slice_exact_used_g_cancel_progress"

#: 历史消费记录里视为「精确」的 source 取值（打印机上报 / 手动录入）
_EXACT_CONSUMPTION_SOURCES = {
    "manual",
    "mqtt_filament_used_g",
    "mqtt_filament_total_g",
    SOURCE_SLICE_EXACT,
    SOURCE_SLICE_EXACT_CANCEL,
}


def exact_plate_usage(path: str | Path, plate_index: int) -> dict[str, Any] | None:
    """提取 3MF 中指定盘的精确切片用量。

    只读 ``Metadata/slice_info.config`` 与 G-code 头部两个成员，
    不解析几何（比 :func:`app.threemf.parse` 轻得多，可在合盘线程安全调用）。

    :returns: exact 快照；无 slice_info / 文件缺失 / 内容损坏时返回 ``None``，
        由调用方回退 ``source: estimated``（本函数失败不抛异常 —— 精确值
        取不到只是降级，不应阻塞合盘主流程）。
    """
    try:
        with zipfile.ZipFile(path) as archive:
            infos = parse_slice_infos(archive)
            info = infos.get(int(plate_index))
            if info is None:
                return None
            header = parse_gcode_header(archive, int(plate_index))
    except (OSError, ValueError, zipfile.BadZipFile, ThreeMFParseError):
        return None

    return {
        "source": SOURCE_EXACT,
        "plate_index": info.plate_index,
        "prediction_s": info.prediction_seconds,
        "weight_g": info.weight_g,
        "pause_count": info.pause_count,
        "filaments": [
            {
                "filament_id": usage.filament_id,
                "tray_info_idx": usage.tray_info_idx,
                "type": usage.type,
                "color": usage.color,
                "used_g": usage.used_g,
                "used_m": usage.used_m,
                "used_for_object": usage.used_for_object,
                "used_for_support": usage.used_for_support,
            }
            for usage in info.filaments
        ],
        "gcode_totals": _gcode_totals(header),
    }


def estimated_usage_fallback(*, name: str, plate_index: int) -> dict[str, Any]:
    """无 slice_info 时的估算占位结构。

    数字**不在合盘侧臆造**：真实估算由 collector 的文件名匹配兜底路径
    （``gcode_estimator.py``）在打印任务阶段提供；这里只把来源如实标记为
    ``estimated``，并保留原有字段。
    """
    return {
        "source": SOURCE_ESTIMATED,
        "name": name,
        "plate_index": int(plate_index),
        "prediction_s": None,
        "weight_g": None,
        "pause_count": None,
        "filaments": [],
        "gcode_totals": None,
    }


def usage_source_for_filaments(filaments_json: Any) -> str:
    """从产物记录的 ``filaments_json`` 推断整体用量来源。

    - 新记录：逐条带 ``usage_source`` 标记 → 全部 exact 才算 exact；
    - 旧记录（T2-3 之前）：``filaments_json`` 一直来自源 3MF 的
      slice_info（精确口径），有条目存在正用量即视为 exact。
    """
    entries = filaments_json if isinstance(filaments_json, list) else []
    dict_entries = [e for e in entries if isinstance(e, dict)]
    marked = [e.get("usage_source") for e in dict_entries if e.get("usage_source") in (SOURCE_EXACT, SOURCE_ESTIMATED)]
    if marked:
        return SOURCE_EXACT if all(m == SOURCE_EXACT for m in marked) else SOURCE_ESTIMATED
    has_usage = any(
        (isinstance(e.get("total_used_g"), (int, float)) and e.get("total_used_g") > 0)
        for e in dict_entries
    )
    return SOURCE_EXACT if has_usage else SOURCE_ESTIMATED


def usage_source_kind(consumption_source: str | None) -> str:
    """把消费记录的 ``source`` 字符串映射到统一的 ``exact | estimated``。

    - ``manual`` / ``mqtt_filament_*``（打印机固件上报的用量）/ 切片精确元数据 → exact；
    - 其余（文件名估算、AMS 剩余百分比差分、预留估算）→ estimated。
    """
    return SOURCE_EXACT if (consumption_source or "") in _EXACT_CONSUMPTION_SOURCES else SOURCE_ESTIMATED


def _positive_grams(value: Any) -> int | None:
    """把正数克重转为整数克；非法、NaN、0 或负数返回 ``None``。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    grams = int(round(number))
    return grams if grams > 0 else None


def _normalize_material(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().upper()
    return normalized or None


def _normalize_hex_color(value: Any) -> str | None:
    """归一化 ``#RRGGBB`` / ``RRGGBBAA`` 颜色，无法识别时返回 ``None``。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.startswith("#"):
        text = text[1:]
    text = text.upper()
    if not text or any(ch not in "0123456789ABCDEF" for ch in text):
        return None
    if len(text) == 8:
        if text.endswith(("FF", "00")):
            text = text[:6]
        elif text.startswith(("FF", "00")):
            text = text[-6:]
        else:
            text = text[-6:]
    if len(text) != 6:
        return None
    return f"#{text}"


def _entry_gcode_slot(entry: Mapping[str, Any], artifact_kind: str | None) -> int | None:
    """取耗材条目的 0-based G-code 槽位。

    新记录显式写 ``gcode_slot``；旧记录按产物种类推导：
    - ``merged``：``slot`` 已是 0-based 全局槽位；
    - ``source_3mf``：``slot`` 是 ``slice_info.config`` 的 1-based filament id，
      需减 1 才能与 AMS 的 0-based tray_id 对齐。
    """
    raw = entry.get("gcode_slot")
    if isinstance(raw, bool):
        raw = None
    if isinstance(raw, int) and raw >= 0:
        return raw
    if isinstance(raw, float) and raw >= 0 and raw.is_integer():
        return int(raw)
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())

    slot = entry.get("slot")
    if isinstance(slot, str) and slot.strip().isdigit():
        slot = int(slot.strip())
    if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
        return None
    kind = (artifact_kind or "merged").strip().lower()
    if kind == "source_3mf":
        return slot - 1 if slot >= 1 else None
    return slot


def _metadata_quality(
    *,
    entry_type: str | None,
    entry_color: str | None,
    tray_meta: Mapping[str, Any],
) -> str:
    """比较一个耗材条目与托盘元数据。

    返回 ``full``（材质和颜色都匹配）、``partial``（已知维度匹配且无冲突）、
    ``unknown``（元数据不足）或 ``mismatch``（任一已知维度冲突）。
    """
    tray_type = _normalize_material(tray_meta.get("material") or tray_meta.get("type"))
    tray_color = _normalize_hex_color(tray_meta.get("color_hex")) or _normalize_hex_color(
        tray_meta.get("color")
    )
    material_match = None
    color_match = None
    if entry_type and tray_type:
        if entry_type != tray_type:
            return "mismatch"
        material_match = True
    if entry_color and tray_color:
        if entry_color != tray_color:
            return "mismatch"
        color_match = True
    if material_match and color_match:
        return "full"
    if material_match or color_match:
        return "partial"
    return "unknown"


def exact_usage_to_trays(
    filaments_json: Any,
    tray_meta_by_tray: Mapping[Any, Any] | None,
    *,
    artifact_kind: str | None = None,
    known_tray_ids: Iterable[int] | None = None,
) -> dict[str, Any]:
    """把产物的精确耗材用量映射到打印机的 AMS 托盘。

    映射优先级：
    1. G-code 槽位直接命中且材质/颜色完全一致；
    2. 材质 + 颜色唯一匹配（允许多盘重映射或源文件槽位与 AMS 当前摆位不同）；
    3. G-code 槽位直接命中且仅单一维度一致（例如颜色名无法转 hex）；
    4. 仅材质/颜色单一维度唯一匹配；
    5. 没有任何可反驳的托盘元数据时，按 G-code 槽位直连。

    同一托盘出现多个候选时不做猜测，该条记入 ``unmatched``，由调用方回退
    到原有打印机上报 / AMS 差分 / 预留策略。``complete`` 为 ``True`` 表示
    所有正用量条目都来自精确切片数据且全部唯一映射成功，调用方可据此
    安全结算；混合 estimated 条目或存在 ``unmatched`` 时一律为 ``False``。
    """
    entries = filaments_json if isinstance(filaments_json, list) else []
    meta_by_id: dict[int, Mapping[str, Any]] = {}
    if isinstance(tray_meta_by_tray, Mapping):
        for key, value in tray_meta_by_tray.items():
            if not isinstance(value, Mapping):
                continue
            try:
                tray_id = int(key)
            except (TypeError, ValueError):
                continue
            if tray_id >= 0:
                meta_by_id[tray_id] = value

    has_known_restriction = known_tray_ids is not None
    known_set: set[int] = set()
    if known_tray_ids is not None:
        for value in known_tray_ids:
            try:
                tray_id = int(value)
            except (TypeError, ValueError):
                continue
            if tray_id >= 0:
                known_set.add(tray_id)
    known_set.update(meta_by_id)

    grams_by_tray: dict[int, int] = {}
    mappings: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    estimated_entries = 0

    for position, raw_entry in enumerate(entries):
        if not isinstance(raw_entry, Mapping):
            continue
        grams = _positive_grams(raw_entry.get("total_used_g"))
        if grams is None:
            continue
        entry_usage_source = raw_entry.get("usage_source")
        if entry_usage_source not in (None, "", SOURCE_EXACT):
            # estimated 与未知来源都不当作精确值；保留 estimated 计数用于
            # 阻止调用方把“部分精确”误当成整单可结算。
            estimated_entries += 1
            continue

        entry_type = _normalize_material(raw_entry.get("type") or raw_entry.get("material"))
        entry_color = _normalize_hex_color(raw_entry.get("color"))
        gcode_slot = _entry_gcode_slot(raw_entry, artifact_kind)
        qualities = {
            tray_id: _metadata_quality(
                entry_type=entry_type,
                entry_color=entry_color,
                tray_meta=meta_by_id[tray_id],
            )
            for tray_id in known_set
            if tray_id in meta_by_id
        }
        full = {tray_id for tray_id, quality in qualities.items() if quality == "full"}
        partial = {
            tray_id for tray_id, quality in qualities.items() if quality in {"full", "partial"}
        }
        has_direct_slot = gcode_slot is not None and (
            gcode_slot in known_set
            or (not has_known_restriction and not known_set)
        )
        direct_quality = qualities.get(gcode_slot) if has_direct_slot else None
        direct_valid = has_direct_slot and direct_quality != "mismatch"

        target: int | None = None
        matched_by: str | None = None
        ambiguous = False
        if direct_valid and direct_quality == "full":
            target, matched_by = gcode_slot, "gcode_slot+material_color"
        elif len(full) == 1:
            target, matched_by = next(iter(full)), "unique_material_color"
        elif len(full) > 1:
            ambiguous = True
        elif direct_valid and direct_quality == "partial":
            target, matched_by = gcode_slot, "gcode_slot+partial_metadata"
        elif len(partial) == 1:
            target, matched_by = next(iter(partial)), "unique_partial_material_color"
        elif len(partial) > 1:
            ambiguous = True
        elif direct_valid:
            target, matched_by = gcode_slot, "gcode_slot"

        if target is None:
            if ambiguous:
                reason = "ambiguous_tray_match"
            elif direct_valid:
                reason = "no_matching_tray"
            elif gcode_slot is not None and direct_quality == "mismatch":
                reason = "gcode_slot_metadata_mismatch"
            else:
                reason = "no_matching_tray"
            unmatched.append(
                {
                    "index": position,
                    "slot": raw_entry.get("slot"),
                    "gcode_slot": gcode_slot,
                    "type": raw_entry.get("type"),
                    "color": raw_entry.get("color"),
                    "grams": grams,
                    "reason": reason,
                }
            )
            continue
        if target in grams_by_tray:
            unmatched.append(
                {
                    "index": position,
                    "slot": raw_entry.get("slot"),
                    "gcode_slot": gcode_slot,
                    "type": raw_entry.get("type"),
                    "color": raw_entry.get("color"),
                    "grams": grams,
                    "reason": f"tray_{target}_already_mapped",
                }
            )
            continue

        grams_by_tray[target] = grams
        mappings.append(
            {
                "index": position,
                "slot": raw_entry.get("slot"),
                "gcode_slot": gcode_slot,
                "tray_id": target,
                "grams": grams,
                "type": raw_entry.get("type"),
                "color": raw_entry.get("color"),
                "matched_by": matched_by,
            }
        )

    return {
        "usage_source": (
            SOURCE_EXACT
            if mappings and estimated_entries == 0
            else SOURCE_ESTIMATED
        ),
        "complete": bool(mappings) and estimated_entries == 0 and not unmatched,
        "estimated_entries": estimated_entries,
        "grams_by_tray": grams_by_tray,
        "mappings": mappings,
        "unmatched": unmatched,
    }


def _gcode_totals(header: Any) -> dict[str, Any] | None:
    """G-code 头部 → 精确总量字典；头部缺失返回 ``None``。"""
    if header is None:
        return None
    return {
        "total_time_s": header.total_estimated_time_seconds,
        "total_layers": header.total_layers,
        "total_weight_g": header.total_filament_weight_g,
        "total_length_mm": header.total_filament_length_mm,
    }
