"""语义阶段解析（T1-2c）。

把合并快照（或 ``print.*`` 字段集合）解析为数字孪生可直接消费的粗粒度语义阶段::

    resolve_stage(state) -> {"stage": str, "stage_raw": dict, "stage_source": str}

- ``stage`` 保守枚举：idle / prepare / heating / leveling / printing / paused /
  finished / failed / filament_change / unknown；
- ``stage_source`` 记录判定用到的字段（如 ``"gcode_state"`` / ``"gcode_state+temper"``）；
- ``stage_raw`` 保留 gcode_state、mc_print_stage、mc_print_sub_stage、stg_cur、
  home_flag 的原始值，供后端与真机校准比对。

重要约束（T0-2 调研结论，勿推翻）：

- A1 的 ``mc_print_stage`` 粒度粗（常见 "1" 空闲/准备、"2" 打印中）；
- ``stg_cur`` 不可靠（打印中与空闲均可为 "0"，结束 "255"）；
- ``mc_print_line_number`` 实测多为 0；
- 固件不回传喷头 X/Y/Z。

因此**不引入未经真机验证的"78 态映射表"**：细分（heating / leveling /
filament_change）全部基于协议字段做保守推断，细分不可靠时宁可直接返回
printing / prepare。整表映射均为"基于协议字段的保守推断，待真机校准"。
"""

from __future__ import annotations

from typing import Any

# 语义阶段保守集合
STAGE_IDLE = "idle"
STAGE_PREPARE = "prepare"
STAGE_HEATING = "heating"
STAGE_LEVELING = "leveling"
STAGE_PRINTING = "printing"
STAGE_PAUSED = "paused"
STAGE_FINISHED = "finished"
STAGE_FAILED = "failed"
STAGE_FILAMENT_CHANGE = "filament_change"
STAGE_UNKNOWN = "unknown"

# 温度细分判定裕量（℃）：当前温度距目标超过该值才视为仍在升温，避免抖动
_TEMPER_MARGIN = 3.0


def _to_int(v: Any) -> int | None:
    """宽容 int 解析（兼容数字字符串，含负号）。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        s = v.strip()
        if s and (s.isdigit() or (s[0] in "+-" and s[1:].isdigit())):
            try:
                return int(s)
            except Exception:
                return None
    return None


def _to_float(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        fv = float(v)
        return fv if fv == fv else None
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


_FAILED_STATES = frozenset({"FAILED", "STOPPED", "CANCELED"})
_PREPARE_STATES = frozenset({"PREPARE", "SLICING"})


def _print_fields(state: Any) -> dict:
    """兼容两种入参：完整 payload（含 print）或直接的 print 字段集合。"""
    if isinstance(state, dict):
        p = state.get("print")
        if isinstance(p, dict):
            return p
        return state
    return {}


def resolve_stage(state: dict) -> dict:
    """解析语义阶段。输入不合法 / 字段缺失时返回 ``unknown``，不抛异常。"""
    p = _print_fields(state)

    gcode_state_raw = p.get("gcode_state")
    stage_raw = {
        "gcode_state": gcode_state_raw,
        "mc_print_stage": p.get("mc_print_stage"),
        "mc_print_sub_stage": p.get("mc_print_sub_stage"),
        "stg_cur": p.get("stg_cur"),
        "home_flag": p.get("home_flag"),
    }

    if not isinstance(gcode_state_raw, str) or not gcode_state_raw.strip():
        return {"stage": STAGE_UNKNOWN, "stage_raw": stage_raw, "stage_source": "none"}
    gs = gcode_state_raw.strip().upper()

    # —— 终态优先 ——
    if gs in _FAILED_STATES:
        return {"stage": STAGE_FAILED, "stage_raw": stage_raw, "stage_source": "gcode_state"}
    if gs == "IDLE":
        return {"stage": STAGE_IDLE, "stage_raw": stage_raw, "stage_source": "gcode_state"}
    if gs in _PREPARE_STATES:
        # 细分（调平/加热预热）不可靠，宁可直接返回 prepare
        return {"stage": STAGE_PREPARE, "stage_raw": stage_raw, "stage_source": "gcode_state"}
    if gs == "PAUSE":
        return {"stage": STAGE_PAUSED, "stage_raw": stage_raw, "stage_source": "gcode_state"}
    if gs == "FINISH":
        return {"stage": STAGE_FINISHED, "stage_raw": stage_raw, "stage_source": "gcode_state"}

    if gs != "RUNNING":
        # 未知 gcode_state 枚举：unknown，不猜测
        return {"stage": STAGE_UNKNOWN, "stage_raw": stage_raw, "stage_source": "gcode_state"}

    # —— RUNNING 细分（保守推断）——
    # 1) 故障优先：print_error 非零（gcode_state 滞后时由它兜底）→ failed
    print_error = _to_int(p.get("print_error"))
    if print_error not in (None, 0):
        return {"stage": STAGE_FAILED, "stage_raw": stage_raw, "stage_source": "print_error"}
    # 2) HMS 故障出现 → failed
    hms = p.get("hms")
    if isinstance(hms, list) and hms:
        return {"stage": STAGE_FAILED, "stage_raw": stage_raw, "stage_source": "hms"}
    # 3) AMS 换料特征：tray_tar（目标槽）与 tray_now（当前槽）不一致 → filament_change
    ams = p.get("ams") if isinstance(p.get("ams"), dict) else {}
    tray_tar = _to_int(ams.get("tray_tar"))
    tray_now = _to_int(ams.get("tray_now"))
    if tray_tar is not None and tray_now is not None and tray_tar != tray_now:
        return {"stage": STAGE_FILAMENT_CHANGE, "stage_raw": stage_raw, "stage_source": "gcode_state+ams"}
    # 4) 加热特征：喷嘴/热床当前温度明显低于目标 → heating
    nozzle_target = _to_float(p.get("nozzle_target_temper"))
    nozzle_cur = _to_float(p.get("nozzle_temper"))
    bed_target = _to_float(p.get("bed_target_temper"))
    bed_cur = _to_float(p.get("bed_temper"))
    heating = (nozzle_target is not None and nozzle_cur is not None and nozzle_target - nozzle_cur > _TEMPER_MARGIN) or (
        bed_target is not None and bed_cur is not None and bed_target - bed_cur > _TEMPER_MARGIN
    )
    if heating:
        return {"stage": STAGE_HEATING, "stage_raw": stage_raw, "stage_source": "gcode_state+temper"}
    # 5) 调平特征（弱信号）：home_flag == 0 且进度尚未起步 → leveling；
    #    不可靠时（进度已起步）宁可直接返回 printing
    progress = _to_int(p.get("mc_percent"))
    if _to_int(p.get("home_flag")) == 0 and progress in (None, 0):
        return {"stage": STAGE_LEVELING, "stage_raw": stage_raw, "stage_source": "gcode_state+home_flag"}
    return {"stage": STAGE_PRINTING, "stage_raw": stage_raw, "stage_source": "gcode_state"}
