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

import zipfile
from pathlib import Path
from typing import Any

from app.threemf import parse_gcode_header
from app.threemf.errors import ThreeMFParseError
from app.threemf.parser import parse_slice_infos

#: 统一来源标记：切片元数据给出的精确值
SOURCE_EXACT = "exact"
#: 统一来源标记：文件名匹配估算（collector 兜底路径）
SOURCE_ESTIMATED = "estimated"

#: 历史消费记录里视为「精确」的 source 取值（打印机上报 / 手动录入）
_EXACT_CONSUMPTION_SOURCES = {
    "manual",
    "mqtt_filament_used_g",
    "mqtt_filament_total_g",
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

    - ``manual`` / ``mqtt_filament_*``（打印机固件上报的用量）→ exact；
    - 其余（文件名估算、AMS 剩余百分比差分、预留估算）→ estimated。
    """
    return SOURCE_EXACT if (consumption_source or "") in _EXACT_CONSUMPTION_SOURCES else SOURCE_ESTIMATED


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
