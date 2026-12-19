"""T0-2 采样脚本纯逻辑单测：_summarize 统计、脱敏函数与 _to_int 转换。

不连接真机，全部基于合成 JSONL 数据；真机字段验证见 docs/真机遥测字段.md。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "sample_mqtt.py"
_spec = importlib.util.spec_from_file_location("sample_mqtt", _SCRIPT_PATH)
sample_mqtt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sample_mqtt)


def _write_jsonl(tmp_path: Path, records: list[object]) -> Path:
    out = tmp_path / "sample.jsonl"
    lines = []
    for rec in records:
        lines.append(rec if isinstance(rec, str) else json.dumps(rec, ensure_ascii=False))
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def _full_snapshot_payload() -> dict:
    return {
        "msg": 0,
        "print": {
            "gcode_state": "RUNNING",
            "layer_num": 108,
            "total_layer_num": 180,
            "mc_print_stage": "2",
            "stg_cur": "0",
            "nozzle_temper": "220.5",
            "nozzle_target_temper": 220,
            "bed_temper": 55.0,
            "bed_target_temper": "55",
            "cooling_fan_speed": "11",
            "heatbreak_fan_speed": "128",
            "home_flag": "0",
            "lights_report": [{"node": "chamber_light", "mode": "on"}],
            "hms": [],
            "printer": {"model": "A1"},
            "ams": {
                "tray_now": "0",
                "tray_tar": "1",
                "tray_pre": "255",
                "ams": [{"id": 0, "tray": [{"id": 0}, {"id": 1}]}],
            },
        },
    }


def _increment_payload() -> dict:
    return {
        "msg": 1,
        "print": {
            "layer_num": 109,
            "nozzle_temper": "221.0",
        },
    }


class TestSummarize:
    def test_full_and_increment_counters(self, tmp_path: Path) -> None:
        out = _write_jsonl(
            tmp_path,
            [
                {"ts": "t0", "topic": "device/SERIAL/report", "payload": _full_snapshot_payload()},
                {"ts": "t1", "topic": "device/SERIAL/report", "payload": _increment_payload()},
                "{not valid json",  # 非法行应被跳过
                {"ts": "t2", "topic": "device/SERIAL/report", "payload": {"other": 1}},  # 无 print 字段只计入 total
            ],
        )
        stats = sample_mqtt._summarize(out, "SE****AL")

        assert stats["total"] == 3
        assert stats["msg0"] == 1
        assert stats["msg1"] == 1
        assert stats["gcode_state"] == {"RUNNING": 1}

    def test_field_extraction_from_full_snapshot(self, tmp_path: Path) -> None:
        out = _write_jsonl(tmp_path, [{"payload": _full_snapshot_payload()}])
        stats = sample_mqtt._summarize(out, "SE****AL")

        assert stats["layer"] == ["108"]
        assert stats["total_layer"] == ["180"]
        assert stats["mc_print_stage"] == ["2"]
        assert stats["stg_cur"] == ["0"]
        assert stats["nozzle"] == ["220.5"]
        assert stats["nozzle_target"] == ["220"]
        assert stats["bed"] == ["55.0"]
        assert stats["bed_target"] == ["55"]
        assert stats["cooling_fan"] == ["11"]
        assert stats["heatbreak_fan"] == ["128"]
        assert stats["home_flag"] == ["0"]
        assert stats["lights"] == ["chamber_light=on"]
        assert stats["hms_count"] == 0
        assert stats["tray_now"] == ["0"]
        assert stats["tray_tar"] == ["1"]
        assert stats["tray_pre"] == ["255"]
        assert stats["printer_model"] == ["A1"]
        assert stats["ams_units"] == 1
        assert stats["ams_trays"] == 2

    def test_increment_merges_field_sets(self, tmp_path: Path) -> None:
        out = _write_jsonl(
            tmp_path,
            [
                {"payload": _full_snapshot_payload()},
                {"payload": _increment_payload()},
            ],
        )
        stats = sample_mqtt._summarize(out, "SE****AL")

        # 增量与全量的字段值应合并进同一个集合
        assert stats["layer"] == ["108", "109"]
        assert stats["nozzle"] == ["220.5", "221.0"]

    def test_nested_print_msg_takes_precedence_over_top_level(self, tmp_path: Path) -> None:
        out = _write_jsonl(
            tmp_path,
            [
                {"payload": {"msg": 0, "print": {"msg": 1, "gcode_state": "IDLE"}}},
                {"payload": {"print": {"msg": 0, "gcode_state": "IDLE"}}},
            ],
        )
        stats = sample_mqtt._summarize(out, "SE****AL")

        assert stats["msg0"] == 1
        assert stats["msg1"] == 1


class TestMasking:
    def test_mask_serial(self) -> None:
        assert sample_mqtt._mask_serial("A1DEMO0001") == "A1DE****01"
        assert sample_mqtt._mask_serial("ABC123") == "AB****"
        assert sample_mqtt._mask_serial("") == "?****"

    def test_mask_ip(self) -> None:
        assert sample_mqtt._mask_ip("192.168.9.37") == "192.168.*.*"
        assert sample_mqtt._mask_ip("not-an-ip") == "*.*.*.*"
        assert sample_mqtt._mask_ip("") == "*.*.*.*"


class TestToInt:
    def test_to_int(self) -> None:
        assert sample_mqtt._to_int("220.5") == 220
        assert sample_mqtt._to_int("11") == 11
        assert sample_mqtt._to_int(255) == 255
        assert sample_mqtt._to_int(True) == 1
        assert sample_mqtt._to_int(3.9) == 3
        assert sample_mqtt._to_int("abc") is None
        assert sample_mqtt._to_int(None) is None
