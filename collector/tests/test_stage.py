"""T1-2c 语义阶段解析（resolve_stage）的回归测试。

映射规则为"基于协议字段的保守推断，待真机校准"（T0-2 结论：
mc_print_stage 粒度粗、stg_cur 不可靠、mc_print_line_number 多数为 0），
因此细分路径一旦不可靠必须退回 printing / prepare，不得猜测。
"""

from __future__ import annotations

from collector.stage import resolve_stage


def _state(**print_fields) -> dict:
    return {"print": print_fields}


def test_idle() -> None:
    r = resolve_stage(_state(gcode_state="IDLE"))
    assert r["stage"] == "idle"
    assert r["stage_source"] == "gcode_state"
    assert r["stage_raw"]["gcode_state"] == "IDLE"


def test_prepare() -> None:
    r = resolve_stage(_state(gcode_state="PREPARE", mc_print_stage="1"))
    assert r["stage"] == "prepare"
    assert r["stage_source"] == "gcode_state"
    # SLICING 同样归为 prepare
    assert resolve_stage(_state(gcode_state="SLICING"))["stage"] == "prepare"


def test_printing_plain() -> None:
    r = resolve_stage(_state(gcode_state="RUNNING", mc_percent=42, mc_print_stage="2"))
    assert r["stage"] == "printing"
    assert r["stage_source"] == "gcode_state"


def test_printing_heating() -> None:
    # 喷嘴当前温度明显低于目标 → heating
    r = resolve_stage(
        _state(gcode_state="RUNNING", nozzle_temper=45.0, nozzle_target_temper=220.0)
    )
    assert r["stage"] == "heating"
    assert r["stage_source"] == "gcode_state+temper"
    # 热床路径同样生效
    r2 = resolve_stage(_state(gcode_state="RUNNING", bed_temper=20.0, bed_target_temper=65.0))
    assert r2["stage"] == "heating"
    # 温度达标（差距在裕量内）→ 不再是 heating
    r3 = resolve_stage(
        _state(gcode_state="RUNNING", nozzle_temper=218.0, nozzle_target_temper=220.0)
    )
    assert r3["stage"] != "heating"


def test_printing_leveling() -> None:
    # 弱信号：home_flag == 0 且进度未起步 → leveling；不可靠时退回 printing
    r = resolve_stage(_state(gcode_state="RUNNING", home_flag=0, mc_percent=0))
    assert r["stage"] == "leveling"
    assert r["stage_source"] == "gcode_state+home_flag"
    # 进度已起步 → 宁可 printing
    r2 = resolve_stage(_state(gcode_state="RUNNING", home_flag=0, mc_percent=15))
    assert r2["stage"] == "printing"
    # home_flag 已置位（归零完成）→ 不判 leveling
    r3 = resolve_stage(_state(gcode_state="RUNNING", home_flag=1, mc_percent=0))
    assert r3["stage"] != "leveling"


def test_printing_filament_change() -> None:
    # AMS 换料特征：tray_tar 与 tray_now 不一致
    r = resolve_stage(
        _state(
            gcode_state="RUNNING",
            mc_percent=33,
            ams={"tray_now": "0", "tray_tar": "2"},
        )
    )
    assert r["stage"] == "filament_change"
    assert r["stage_source"] == "gcode_state+ams"
    # 一致或缺失 → 不是换料
    assert resolve_stage(
        _state(gcode_state="RUNNING", ams={"tray_now": "0", "tray_tar": "0"})
    )["stage"] != "filament_change"


def test_paused_and_finished() -> None:
    assert resolve_stage(_state(gcode_state="PAUSE"))["stage"] == "paused"
    assert resolve_stage(_state(gcode_state="FINISH"))["stage"] == "finished"


def test_failed_gcode_state_and_print_error() -> None:
    # FAILED / STOPPED / CANCELED 终态
    assert resolve_stage(_state(gcode_state="FAILED"))["stage"] == "failed"
    assert resolve_stage(_state(gcode_state="STOPPED"))["stage"] == "failed"
    # gcode_state 滞后仍为 RUNNING，但 print_error 非零 → failed
    r = resolve_stage(_state(gcode_state="RUNNING", print_error="07038012"))
    assert r["stage"] == "failed"
    assert r["stage_source"] == "print_error"
    # HMS 故障出现 → failed
    r2 = resolve_stage(
        _state(gcode_state="RUNNING", hms=[{"attr": 1795, "code": 32786}])
    )
    assert r2["stage"] == "failed"
    assert r2["stage_source"] == "hms"
    # print_error == 0 且无 HMS → 不误判
    assert resolve_stage(_state(gcode_state="RUNNING", print_error=0))["stage"] != "failed"


def test_unknown_and_missing() -> None:
    # 未知枚举不猜测
    r = resolve_stage(_state(gcode_state="SOMETHING_ELSE"))
    assert r["stage"] == "unknown"
    assert r["stage_source"] == "gcode_state"
    # gcode_state 缺失 / 类型异常 → unknown，不抛异常
    assert resolve_stage(_state())["stage"] == "unknown"
    assert resolve_stage(_state(gcode_state=None))["stage"] == "unknown"
    assert resolve_stage(_state(gcode_state=42))["stage"] == "unknown"
    assert resolve_stage({})["stage"] == "unknown"
    assert resolve_stage(None)["stage"] == "unknown"


def test_stage_raw_preserves_original_values() -> None:
    # stage_raw 保留原始值（含字符串形态），供真机校准比对
    r = resolve_stage(
        _state(
            gcode_state="RUNNING",
            mc_print_stage="2",
            mc_print_sub_stage="0",
            stg_cur="0",
            home_flag="1",
        )
    )
    assert r["stage_raw"] == {
        "gcode_state": "RUNNING",
        "mc_print_stage": "2",
        "mc_print_sub_stage": "0",
        "stg_cur": "0",
        "home_flag": "1",
    }


def test_accepts_flat_print_fields_dict() -> None:
    # 兼容直接传入 print.* 字段集合（无 print 包裹层）
    r = resolve_stage({"gcode_state": "PAUSE"})
    assert r["stage"] == "paused"
