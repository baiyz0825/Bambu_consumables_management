"""MQTT payload 归一化（T1-2a 自 main.py 迁出）。

职责：把 ``device/{serial}/report`` 的合并快照（或原始 payload，兼容旧路径）压成
``normalized_events.data_json`` 所需的扁平 dict。列结构不变（schema 与 backend 对齐），
新增字段一律进 ``data_json`` JSON 列，由后端按需读取。

T1-2b 新增字段（缺失为 ``None``）：
``print_type`` / ``s_obj`` / ``stg_cur`` / ``stg`` / ``mc_percent`` /
``mc_print_line_number`` / ``stage`` / ``stage_raw`` / ``stage_source``。
（``gcode_file``、``subtask_name``、``mc_remaining_time``、``print_error``、
``home_flag``、``mc_print_sub_stage`` 迁移前已存在，此处保持原取值路径。）

字段位置兼容：部分固件把字段放在 payload 顶层而非 ``print.*``，取值时先查
``print.*`` 再回退顶层（``_pick``）。
"""

from __future__ import annotations

from typing import Any

from collector.stage import resolve_stage

_U32_MAX = 0xFFFFFFFF
_I32_MAX = 2**31 - 1
_I32_MIN = -(2**31)


def _pick(p: dict, payload: dict, key: str) -> Any:
    """取 ``print.<key>``，缺失时回退 payload 顶层 ``<key>``。"""
    if key in p:
        return p.get(key)
    return payload.get(key)


def _to_int(v: object) -> int | None:
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        vv = v.strip()
        if vv.isdigit():
            try:
                return int(vv)
            except Exception:
                return None
    return None


def _to_int32(v: object) -> int | None:
    """print_error 解析：JSON 里可能是字符串；按 32 位整数口径处理。

    - 接受 int / 纯数字字符串（含负号，错误码可为负）；
    - 落在 signed 32 位范围内原样返回；
    - 落在 unsigned 32 位高位区间（位域固件常见）也原样保留，便于按位排查；
    - 超出 32 位口径的值视为不可信，返回 ``None``。
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        parsed = v
    elif isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            parsed = int(s, 10)
        except ValueError:
            return None
    else:
        return None
    if _I32_MIN <= parsed <= _I32_MAX:
        return parsed
    if 0 <= parsed <= _U32_MAX:
        return parsed
    return None


def _to_float(v: object) -> float | None:
    if isinstance(v, (int, float)):
        fv = float(v)
        return fv if fv == fv else None  # NaN guard
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            fv = float(s)
            return fv if fv == fv else None
        except Exception:
            return None
    return None


def _normalize_color_hex(v: object) -> str | None:
    """
    Normalize Bambu color field to '#RRGGBB' when possible.
    Accepts: 'FFFFFF', '#FFFFFF', 'FFFFFFFF' (take last 6), etc.
    """
    if not isinstance(v, str):
        return None
    s0 = v.strip()
    if not s0:
        return None
    raw = s0[1:].strip() if s0.startswith("#") else s0
    hx = raw.upper()
    if not hx:
        return None
    if not all(c in "0123456789ABCDEF" for c in hx):
        return None
    if len(hx) == 8:
        # Bambu tray_color often looks like RRGGBBAA (alpha last), e.g. '8E9089FF'.
        # Some other sources use AARRGGBB. Use simple heuristics to support both.
        if hx.endswith(("FF", "00")):
            return f"#{hx[:6]}"
        if hx.startswith(("FF", "00")):
            return f"#{hx[-6:]}"
        # ambiguous: keep previous behavior
        return f"#{hx[-6:]}"
    if len(hx) == 6:
        return f"#{hx}"
    return None


def _normalize_filament_items(print_obj: dict) -> list[dict]:
    """
    Best-effort extraction for slice estimated / runtime filament usage.
    Field names vary between firmwares; we keep a normalized subset + raw for debugging.
    """
    raw_items = print_obj.get("filament")
    if not isinstance(raw_items, list):
        return []

    out: list[dict] = []
    for idx, it in enumerate(raw_items):
        if not isinstance(it, dict):
            continue

        tray_id = (
            _to_int(it.get("tray_id"))
            or _to_int(it.get("tray"))
            or _to_int(it.get("trayId"))
            or _to_int(it.get("ams_tray"))
        )

        material = it.get("type") or it.get("tray_type") or it.get("material")
        material_s = material if isinstance(material, str) and material.strip() else None
        color_hex = _normalize_color_hex(it.get("color") or it.get("tray_color") or it.get("colour"))

        used_len = _to_float(it.get("used") or it.get("used_len") or it.get("used_mm") or it.get("length_used"))
        total_len = _to_float(it.get("total") or it.get("total_len") or it.get("total_mm") or it.get("length_total"))

        used_g = _to_float(
            it.get("used_g")
            or it.get("used_grams")
            or it.get("grams_used")
            or it.get("weight_used")
            or it.get("used_weight")
        )
        total_g = _to_float(
            it.get("total_g")
            or it.get("total_grams")
            or it.get("grams_total")
            or it.get("weight_total")
            or it.get("total_weight")
        )

        gcode = it.get("gcode") or it.get("extruder") or it.get("tool")
        gcode_s = str(gcode).strip() if gcode is not None and str(gcode).strip() else None

        out.append(
            {
                "idx": idx,
                "tray_id": tray_id,
                "type": material_s,
                "color_hex": color_hex,
                "gcode": gcode_s,
                "used_mm": used_len,
                "total_mm": total_len,
                "used_g": used_g,
                "total_g": total_g,
                "raw": it,
            }
        )

    return out


def _hms_to_ecode(attr: object, code: object) -> str | None:
    """把 MQTT 里的 ``{attr, code}`` 整数拼成 8 位 ecode（attr 在前，各 4 位 hex）。

    例：``attr=1795(0x0703)`` + ``code=32786(0x8012)`` → ``"07038012"``，
    该字符串即 Bambu Studio 的 ``hms_*.json`` 码表主键。
    """
    a = _to_int(attr)
    c = _to_int(code)
    if a is None or c is None:
        return None
    return f"{a & 0xFFFF:04X}{c & 0xFFFF:04X}"


def _normalize_hms(print_obj: dict) -> list[dict]:
    """归一化 HMS 故障列表，附带 ecode 与模块号。"""
    raw = print_obj.get("hms")
    if not isinstance(raw, list):
        return []

    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        ecode = _hms_to_ecode(item.get("attr"), item.get("code"))
        if ecode is None:
            continue
        out.append(
            {
                "attr": _to_int(item.get("attr")),
                "code": _to_int(item.get("code")),
                "ecode": ecode,
                # 前两位为模块号（07=AMS、05=主板、03=运动控制…），用于 3D 故障部件定位
                "module": ecode[:2],
                "action": _to_int(item.get("action")),
                "timestamp": _to_int(item.get("timestamp")),
            }
        )

    # 排序保证签名稳定：固件上报顺序可能抖动
    out.sort(key=lambda x: x["ecode"])
    return out


def _normalize_lights(print_obj: dict) -> dict[str, str]:
    """把 ``lights_report`` 列表压成 ``{node: mode}``。"""
    raw = print_obj.get("lights_report")
    if not isinstance(raw, list):
        return {}

    lights: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        node = item.get("node")
        mode = item.get("mode")
        if isinstance(node, str) and isinstance(mode, str):
            lights[node] = mode
    return lights


def _normalize_s_obj(v: object) -> Any:
    """``s_obj``（跳过对象 id）：字符串 / 数字 / 列表形态并存。

    如实保留原始类型（str 去首尾空白，其余原样），无法识别的结构原样透传，
    由后端按需解析。记录约定见 docs/真机遥测字段.md。
    """
    if isinstance(v, str):
        return v.strip() or None
    return v


def _normalize_event_from_payload(payload: dict) -> dict | None:
    # 只关心 print 字段（按 docs/局域网读取方法.md 的描述）
    p = payload.get("print")
    if not isinstance(p, dict):
        return None

    gcode_state = p.get("gcode_state")
    progress = p.get("mc_percent") or p.get("progress") or p.get("mc_print_percent")
    try:
        progress_int = int(progress) if progress is not None else None
    except Exception:
        progress_int = None

    ams = p.get("ams") if isinstance(p.get("ams"), dict) else None
    tray_now_raw = ams.get("tray_now") if isinstance(ams, dict) else None

    trays: list[dict] = []
    if isinstance(ams, dict):
        # Some firmwares report trays directly under `ams.tray`
        if isinstance(ams.get("tray"), list):
            trays.extend([t for t in ams["tray"] if isinstance(t, dict)])
        # More commonly: `ams.ams` is a list of AMS units, each has `tray` list
        if isinstance(ams.get("ams"), list):
            for unit in ams["ams"]:
                if isinstance(unit, dict) and isinstance(unit.get("tray"), list):
                    trays.extend([t for t in unit["tray"] if isinstance(t, dict)])

    tray_now = _to_int(tray_now_raw)

    tray_list = []
    for t in trays:
        # id/tray_now are often strings in payload
        tid = _to_int(t.get("id"))
        if tid is None:
            continue
        tray_list.append(
            {
                "id": tid,
                "type": t.get("tray_type") or t.get("type"),
                "color": t.get("tray_color") or t.get("color"),
                "remain": t.get("remain"),
                # Useful for future auto-mapping / debugging
                "tag_uid": t.get("tag_uid"),
                "tray_uuid": t.get("tray_uuid"),
                "tray_id_name": t.get("tray_id_name"),
            }
        )

    filament_items = _normalize_filament_items(p)

    # 换料过程：tray_tar=目标槽、tray_pre=上次使用的槽（数字孪生换料动画用）
    tray_tar = _to_int(ams.get("tray_tar")) if isinstance(ams, dict) else None
    tray_pre = _to_int(ams.get("tray_pre")) if isinstance(ams, dict) else None

    stage_info = resolve_stage(payload)

    return {
        # —— 基础状态 ——
        "gcode_state": gcode_state,
        "progress": progress_int,
        # mc_percent：与 progress 同源（mc_percent 字段本身，0-100），独立成键便于后端直读
        "mc_percent": progress_int,
        "mc_remaining_time": p.get("mc_remaining_time"),
        "gcode_start_time": p.get("gcode_start_time"),
        "gcode_file": p.get("gcode_file"),
        "task_id": p.get("task_id") or p.get("job_id") or p.get("subtask_id"),
        "subtask_id": p.get("subtask_id"),
        "subtask_name": p.get("subtask_name"),
        "print_type": _pick(p, payload, "print_type"),
        # s_obj（跳过对象 id）：str/int/list 形态并存，如实保留原始类型（str 规范去空白）
        "s_obj": _normalize_s_obj(_pick(p, payload, "s_obj")),
        # —— 温度（孪生：喷嘴/热床/腔体颜色渐变与数值标签）——
        "nozzle_temper": _to_float(p.get("nozzle_temper")),
        "nozzle_target_temper": _to_float(p.get("nozzle_target_temper")),
        "bed_temper": _to_float(p.get("bed_temper")),
        "bed_target_temper": _to_float(p.get("bed_target_temper")),
        "chamber_temper": _to_float(p.get("chamber_temper")),
        # —— 层 / 阶段（孪生：Z 轴高度与动作动画）——
        "layer_num": _to_int(p.get("layer_num")),
        "total_layer_num": _to_int(p.get("total_layer_num")),
        "mc_print_stage": _to_int(p.get("mc_print_stage")),
        "mc_print_sub_stage": _to_int(p.get("mc_print_sub_stage")),
        # 不可靠（实测多为 0）：不能用于逐层定位，仅留存供真机校准比对
        "mc_print_line_number": _to_int(p.get("mc_print_line_number")),
        # stg_cur 不可靠（打印中/空闲均可为 "0"，结束 "255"），谨慎用于孪生动画
        "stg_cur": _to_int(p.get("stg_cur")),
        # stg：阶段名栈（部分固件出现），string/list 形态并存，如实保留原始类型
        "stg": _pick(p, payload, "stg"),
        # —— 风扇 / 灯 / 速度（孪生：扇叶转速、腔灯发光、速度档）——
        "cooling_fan_speed": _to_int(p.get("cooling_fan_speed")),
        "big_fan1_speed": _to_int(p.get("big_fan1_speed")),
        "big_fan2_speed": _to_int(p.get("big_fan2_speed")),
        "heatbreak_fan_speed": _to_int(p.get("heatbreak_fan_speed")),
        "lights": _normalize_lights(p),
        "spd_lvl": _to_int(p.get("spd_lvl")),
        "spd_mag": _to_int(p.get("spd_mag")),
        # —— 故障（孪生：错误弹窗 + 部件红闪）——
        "hms": _normalize_hms(p),
        # print_error：32 位整数口径（JSON 里可能是字符串），见 _to_int32
        "print_error": _to_int32(_pick(p, payload, "print_error")),
        "fail_reason": p.get("fail_reason") if isinstance(p.get("fail_reason"), str) else None,
        # —— 归零标志 ——
        "home_flag": _to_int(p.get("home_flag")),
        # —— AMS（保留原有结构，补充换料过程字段）——
        "tray_now": tray_now,
        "tray_pre": tray_pre,
        "tray_tar": tray_tar,
        "ams_trays": tray_list,
        "filament": filament_items,
        # —— 语义阶段（T1-2c，保守推断，待真机校准）——
        "stage": stage_info["stage"],
        "stage_raw": stage_info["stage_raw"],
        "stage_source": stage_info["stage_source"],
    }
