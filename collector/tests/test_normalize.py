"""采集端归一化与事件推导的回归测试。

这些字段直接决定数字孪生能表现什么（温度、层高、风扇、灯、故障定位），
因此每新增一个字段都要有测试兜底，避免固件字段类型变化时静默失效。
"""

from __future__ import annotations

from collector.main import (
    _derive_event_type,
    _hms_signature,
    _hms_to_ecode,
    _normalize_event_from_payload,
    _normalize_hms,
    _should_skip_normalized_event,
    _state_signature,
)


def _payload(**print_fields) -> dict:
    base: dict = {"gcode_state": "RUNNING", "mc_percent": 42}
    base.update(print_fields)
    return {"print": base}


def test_temperature_and_layer_fields() -> None:
    n = _normalize_event_from_payload(
        _payload(
            nozzle_temper=215.6,
            nozzle_target_temper=220.0,
            bed_temper=60.1,
            bed_target_temper=60.0,
            layer_num=125,
            total_layer_num=250,
        )
    )
    assert n is not None
    assert n["nozzle_temper"] == 215.6
    assert n["nozzle_target_temper"] == 220.0
    assert n["bed_temper"] == 60.1
    assert n["bed_target_temper"] == 60.0
    assert n["layer_num"] == 125
    assert n["total_layer_num"] == 250


def test_fan_and_speed_accept_string_values() -> None:
    # 固件把风扇转速 / 速度档上报为字符串，不能只按 int 解析
    n = _normalize_event_from_payload(
        _payload(
            cooling_fan_speed="128",
            big_fan1_speed="80",
            heatbreak_fan_speed="255",
            spd_lvl="2",
            spd_mag="100",
        )
    )
    assert n is not None
    assert n["cooling_fan_speed"] == 128
    assert n["big_fan1_speed"] == 80
    assert n["heatbreak_fan_speed"] == 255
    assert n["spd_lvl"] == 2
    assert n["spd_mag"] == 100


def test_lights_report_flattened() -> None:
    n = _normalize_event_from_payload(
        _payload(
            lights_report=[
                {"node": "chamber_light", "mode": "on"},
                {"node": "work_light", "mode": "off"},
            ]
        )
    )
    assert n is not None
    assert n["lights"] == {"chamber_light": "on", "work_light": "off"}


def test_tray_transition_fields() -> None:
    n = _normalize_event_from_payload(
        _payload(
            ams={
                "tray_now": "0",
                "tray_pre": "2",
                "tray_tar": "1",
                "tray": [{"id": "0", "tray_type": "PETG", "tray_color": "F6DA5AFF"}],
            }
        )
    )
    assert n is not None
    assert n["tray_now"] == 0
    assert n["tray_pre"] == 2
    assert n["tray_tar"] == 1


def test_hms_ecode_composition() -> None:
    # ecode = attr(4 位 hex) + code(4 位 hex)
    assert _hms_to_ecode(1795, 32786) == "07038012"
    assert _hms_to_ecode(7, 0x8012) == "00078012"
    assert _hms_to_ecode(None, 1) is None
    assert _hms_to_ecode(1, None) is None


def test_hms_normalized_with_module_prefix() -> None:
    items = _normalize_hms(
        {
            "hms": [
                {"attr": 1795, "code": 32786, "action": 0, "timestamp": 1761352945},
                {"attr": 1285, "code": 32785},
            ]
        }
    )
    # 输出按 ecode 排序，保证签名稳定
    assert [item["ecode"] for item in items] == ["05058011", "07038012"]
    assert items[0]["module"] == "05"
    assert items[1]["module"] == "07"
    assert items[1]["action"] == 0


def test_hms_signature_none_when_empty() -> None:
    assert _hms_signature({"hms": []}) is None
    assert _hms_signature({}) is None
    sig = _hms_signature({"hms": [{"ecode": "07038012"}]})
    assert isinstance(sig, str) and len(sig) == 64


def test_event_type_hms_takes_priority() -> None:
    sig = "a" * 64
    # 故障出现：gcode_state 可能仍是 RUNNING，只靠状态机发现不了
    assert _derive_event_type("RUNNING", "RUNNING", sig, None) == "HmsError"
    # 同一故障持续：走原去重逻辑
    assert _derive_event_type("RUNNING", "RUNNING", sig, sig) == "PrintProgress"
    # 故障清除
    assert _derive_event_type("RUNNING", "RUNNING", None, sig) == "HmsCleared"


def test_event_type_state_machine_unchanged() -> None:
    assert _derive_event_type("RUNNING", "IDLE", None, None) == "PrintStarted"
    assert _derive_event_type("FINISH", "RUNNING", None, None) == "PrintEnded"
    assert _derive_event_type("FAILED", "RUNNING", None, None) == "PrintFailed"
    assert _derive_event_type("RUNNING", "RUNNING", None, None) == "PrintProgress"


def test_state_signature_ignores_full_snapshot_flag() -> None:
    n = _normalize_event_from_payload(_payload(lights_report=[{"node": "chamber_light", "mode": "off"}]))
    assert n is not None
    assert _state_signature({**n, "is_full_snapshot": True}) == _state_signature(
        {**n, "is_full_snapshot": False}
    )


def test_state_change_without_progress_change_is_not_deduped() -> None:
    base = _normalize_event_from_payload(
        _payload(
            lights_report=[{"node": "chamber_light", "mode": "off"}],
            nozzle_temper=30.0,
            cooling_fan_speed=0,
        )
    )
    changed = {
        **base,
        "lights": {"chamber_light": "on"},
        "nozzle_temper": 215.0,
        "cooling_fan_speed": 128,
    }
    assert _state_signature(changed) != _state_signature(base)
    assert not _should_skip_normalized_event(
        event_type="PrintProgress",
        progress=base["progress"],
        last_progress=base["progress"],
        ams_sig="same",
        last_ams_sig="same",
        filament_sig="same",
        last_filament_sig="same",
        estimate_sig="same",
        last_estimate_sig="same",
        state_sig=_state_signature(changed),
        last_state_sig=_state_signature(base),
    )
    assert _should_skip_normalized_event(
        event_type="PrintProgress",
        progress=base["progress"],
        last_progress=base["progress"],
        ams_sig="same",
        last_ams_sig="same",
        filament_sig="same",
        last_filament_sig="same",
        estimate_sig="same",
        last_estimate_sig="same",
        state_sig=_state_signature(base),
        last_state_sig=_state_signature(base),
    )


def test_missing_fields_do_not_break_normalization() -> None:
    n = _normalize_event_from_payload({"print": {"gcode_state": "IDLE"}})
    assert n is not None
    assert n["nozzle_temper"] is None
    assert n["layer_num"] is None
    assert n["hms"] == []
    assert n["lights"] == {}
    assert n["tray_pre"] is None


# —— T1-2b 新增字段 ——


def test_new_fields_present_and_typed() -> None:
    n = _normalize_event_from_payload(
        _payload(
            print_type="cloud",
            s_obj=["1", "3"],
            mc_percent=48,
            mc_remaining_time=120,
            print_error=0,
            home_flag=1,
            mc_print_sub_stage="1",
            stg_cur="2",
            stg=["FITTING"],
            mc_print_line_number=0,
        )
    )
    assert n is not None
    assert n["print_type"] == "cloud"
    # 列表形态如实保留
    assert n["s_obj"] == ["1", "3"]
    assert n["mc_percent"] == 48
    assert n["mc_remaining_time"] == 120
    assert n["print_error"] == 0
    assert n["home_flag"] == 1
    assert n["mc_print_sub_stage"] == 1
    assert n["stg_cur"] == 2
    assert n["stg"] == ["FITTING"]
    assert n["mc_print_line_number"] == 0
    # 已有字段保持原约定
    assert n["gcode_file"] is None
    assert n["subtask_name"] is None
    # 语义阶段三键必须存在
    assert set(n["stage_raw"].keys()) == {
        "gcode_state",
        "mc_print_stage",
        "mc_print_sub_stage",
        "stg_cur",
        "home_flag",
    }


def test_string_numbers_converted() -> None:
    # JSON 里 mc_percent / print_error / stg_cur / mc_print_sub_stage 可能是字符串
    n = _normalize_event_from_payload(
        _payload(
            mc_percent="37",
            print_error="123456",
            stg_cur="0",
            mc_print_sub_stage="2",
            mc_print_line_number="0",
            home_flag="1",
        )
    )
    assert n is not None
    assert n["mc_percent"] == 37
    assert n["progress"] == 37
    assert n["print_error"] == 123456
    assert n["stg_cur"] == 0
    assert n["mc_print_sub_stage"] == 2
    assert n["mc_print_line_number"] == 0
    assert n["home_flag"] == 1


def test_print_error_32bit_boundaries() -> None:
    # 32 位口径：signed 范围原样；unsigned 高位区间（位域）保留；超出视为不可信
    assert _normalize_event_from_payload(_payload(print_error="2147483647"))["print_error"] == 2147483647
    assert _normalize_event_from_payload(_payload(print_error=-1))["print_error"] == -1
    assert _normalize_event_from_payload(_payload(print_error="4294967295"))["print_error"] == 4294967295
    assert _normalize_event_from_payload(_payload(print_error="99999999999"))["print_error"] is None
    assert _normalize_event_from_payload(_payload(print_error="abc"))["print_error"] is None


def test_s_obj_shapes_preserved() -> None:
    # 字符串 / 数字 / 列表形态并存：str 规范去空白，其余如实保留
    assert _normalize_event_from_payload(_payload(s_obj=" 7 "))["s_obj"] == "7"
    assert _normalize_event_from_payload(_payload(s_obj=7))["s_obj"] == 7
    assert _normalize_event_from_payload(_payload(s_obj=["1", "3"]))["s_obj"] == ["1", "3"]
    assert _normalize_event_from_payload(_payload(s_obj=""))["s_obj"] is None
    assert _normalize_event_from_payload(_payload())["s_obj"] is None


def test_fields_fall_back_to_payload_top_level() -> None:
    # 部分固件把字段放在顶层而非 print.*
    payload = {"print": {"gcode_state": "RUNNING"}, "print_type": "local", "s_obj": "5"}
    n = _normalize_event_from_payload(payload)
    assert n is not None
    assert n["print_type"] == "local"
    assert n["s_obj"] == "5"


def test_stage_keys_in_normalized_output() -> None:
    n = _normalize_event_from_payload(_payload(gcode_state="RUNNING", mc_percent=42))
    assert n is not None
    assert n["stage"] == "printing"
    assert n["stage_source"] == "gcode_state"
    assert n["stage_raw"]["gcode_state"] == "RUNNING"

