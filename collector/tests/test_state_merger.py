"""状态合并器（state_merger）单测：全量+增量合并、AMS 按 id 合并、
sequence_id 去重、乱序后全量重置、hms 整体替换、未知字段保留、重连 reset。
"""

from __future__ import annotations

from collector.main import _normalize_event_from_payload
from collector.state_merger import (
    MergeResult,
    PrinterStateMerger,
    merge_payload,
    new_state,
)


def _full_payload(**overrides) -> dict:
    """模拟 pushall 后收到的全量快照（msg == 0）。"""
    p: dict = {
        "msg": 0,
        "sequence_id": "1",
        "gcode_state": "RUNNING",
        "mc_percent": 50,
        "nozzle_temper": "220.5",
        "bed_temper": "55.0",
        "gcode_file": "demo.gcode.3mf",
        "task_id": 123,
        "hms": [{"attr": 1795, "code": 32786}],
        "lights_report": [{"node": "chamber_light", "mode": "on"}],
        "custom_vendor_key": {"firmware": "01.09.00.00"},
        "ams": {
            "tray_now": "0",
            "version": 4,
            "ams": [
                {
                    "id": "0",
                    "humidity": "5",
                    "temp": "30",
                    "tray": [
                        {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 90},
                        {"id": "1", "tray_type": "PETG", "tray_color": "FF0000FF", "remain": 80},
                    ],
                },
                {
                    "id": "1",
                    "humidity": "6",
                    "tray": [
                        {"id": "0", "tray_type": "TPU", "tray_color": "00FF00FF", "remain": 70},
                    ],
                },
            ],
        },
    }
    p.update(overrides)
    return {"print": p}


def _increment(seq: int | str | None, **print_fields) -> dict:
    """模拟增量报文（msg == 1），只携带变化的字段。"""
    p: dict = {"msg": 1, **print_fields}
    if seq is not None:
        p["sequence_id"] = str(seq) if isinstance(seq, int) else seq
    return {"print": p}


def _find_tray(snapshot: dict, unit_id: int, tray_id: int) -> dict:
    units = snapshot["print"]["ams"]["ams"]
    unit = next(u for u in units if int(u["id"]) == unit_id)
    return next(t for t in unit["tray"] if int(t["id"]) == tray_id)


class TestFullThenIncremental:
    def test_full_snapshot_accepted_and_stored(self) -> None:
        merger = PrinterStateMerger()
        result = merger.merge(_full_payload())
        assert isinstance(result, MergeResult)
        assert result.applied is True
        assert result.is_full is True
        assert result.dropped is False
        assert result.snapshot["print"]["gcode_state"] == "RUNNING"
        assert merger.state["max_sequence_id"] == 1

    def test_incremental_keeps_full_fields(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        result = merger.merge(_increment(2, mc_percent=51, nozzle_temper="221.0"))

        assert result.applied is True
        assert result.is_full is False
        snap = result.snapshot["print"]
        # 增量字段覆盖
        assert snap["mc_percent"] == 51
        assert snap["nozzle_temper"] == "221.0"
        # 全量字段保留
        assert snap["gcode_state"] == "RUNNING"
        assert snap["gcode_file"] == "demo.gcode.3mf"
        assert snap["task_id"] == 123
        # sequence_id 保留固件原始形态（str/int 均可），内部按 int 跟踪
        assert int(snap["sequence_id"]) == 2
        assert merger.state["max_sequence_id"] == 2

    def test_msg_missing_treated_as_full(self) -> None:
        merger = PrinterStateMerger()
        payload = _full_payload()
        payload["print"].pop("msg")
        result = merger.merge(payload)
        assert result.is_full is True
        assert result.applied is True

    def test_msg_string_values(self) -> None:
        merger = PrinterStateMerger()
        full = _full_payload()
        full["print"]["msg"] = "0"
        assert merger.merge(full).is_full is True
        inc = _increment(2, mc_percent=51)
        inc["print"]["msg"] = "1"
        result = merger.merge(inc)
        # 字符串 msg 也按增量合并
        assert result.is_full is False
        assert result.applied is True

    def test_normalize_from_merged_snapshot(self) -> None:
        """归一化基于合并快照：增量之后温度/AMS 依然完整。"""
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        merged = merger.merge(_increment(2, mc_percent=51)).snapshot
        n = _normalize_event_from_payload(merged)
        assert n is not None
        assert n["progress"] == 51
        assert n["nozzle_temper"] == 220.5
        assert len(n["ams_trays"]) == 3
        assert n["hms"] != []


class TestAmsMergeById:
    def test_tray_partial_field_merge(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        # 只更新 unit0 / tray0 的 remain，其余字段缺失
        result = merger.merge(
            _increment(
                2,
                ams={"ams": [{"id": "0", "tray": [{"id": "0", "remain": 85}]}]},
            )
        )
        assert result.applied is True
        snap = result.snapshot["print"]["ams"]
        tray0 = _find_tray(result.snapshot, 0, 0)
        # 部分字段增量：旧值保留
        assert tray0["tray_type"] == "PLA"
        assert tray0["tray_color"] == "FFFFFFFF"
        assert tray0["remain"] == 85
        # 未提及的托盘 / 单元 / 单元字段原样保留
        assert _find_tray(result.snapshot, 0, 1)["remain"] == 80
        assert _find_tray(result.snapshot, 1, 0)["tray_type"] == "TPU"
        unit0 = next(u for u in snap["ams"] if int(u["id"]) == 0)
        assert unit0["humidity"] == "5"
        assert unit0["temp"] == "30"
        assert snap["tray_now"] == "0"
        assert snap["version"] == 4

    def test_new_tray_appended(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        result = merger.merge(
            _increment(
                2,
                ams={"ams": [{"id": "0", "tray": [{"id": "2", "tray_type": "ABS", "remain": 10}]}]},
            )
        )
        tray2 = _find_tray(result.snapshot, 0, 2)
        assert tray2["tray_type"] == "ABS"
        # 原有托盘仍在
        assert _find_tray(result.snapshot, 0, 0)["remain"] == 90
        assert _find_tray(result.snapshot, 0, 1)["remain"] == 80

    def test_top_level_tray_list_merged_by_id(self) -> None:
        """部分固件把托盘直接放在 ``ams.tray`` 下，同样按 id 合并。"""
        merger = PrinterStateMerger()
        full = _full_payload()
        full["print"]["ams"]["tray"] = [{"id": "0", "tray_type": "PLA", "remain": 90}]
        merger.merge(full)
        result = merger.merge(
            _increment(2, ams={"tray": [{"id": "0", "remain": 60}]})
        )
        tray = next(
            t for t in result.snapshot["print"]["ams"]["tray"] if int(t["id"]) == 0
        )
        assert tray["tray_type"] == "PLA"
        assert tray["remain"] == 60

    def test_list_without_id_replaced_wholesale(self) -> None:
        """新条目缺 id 时放弃按 id 合并，整体替换（不会混入旧条目）。"""
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        result = merger.merge(_increment(2, ams={"ams": [{"humidity": "9"}]}))
        assert result.snapshot["print"]["ams"]["ams"] == [{"humidity": "9"}]


class TestSequenceIdDedup:
    def test_duplicate_increment_dropped(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        first = merger.merge(_increment(2, mc_percent=51))
        assert first.applied is True

        dup = merger.merge(_increment(2, mc_percent=99))
        assert isinstance(dup, MergeResult)
        assert dup.applied is False
        assert dup.dropped is True
        assert dup.snapshot is None
        assert merger.dropped_count == 1
        # 快照未被重复报文污染
        assert merger.state["snapshot"]["print"]["mc_percent"] == 51

    def test_stale_increment_dropped(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        merger.merge(_increment(5, mc_percent=55))
        stale = merger.merge(_increment(3, mc_percent=1))
        assert stale.applied is False
        assert stale.dropped is True
        assert merger.state["snapshot"]["print"]["mc_percent"] == 55
        assert merger.state["dropped_count"] == 1

    def test_merge_payload_function_drops_and_counts(self) -> None:
        """纯函数形态：丢弃时快照不变、dropped_count +1。"""
        state = new_state()
        state, is_full = merge_payload(state, _full_payload())
        assert is_full is True
        state, is_full = merge_payload(state, _increment(3, mc_percent=53))
        assert is_full is False
        assert state["snapshot"]["print"]["mc_percent"] == 53
        state, is_full = merge_payload(state, _increment(2, mc_percent=1))
        assert is_full is False
        assert state["dropped_count"] == 1
        assert state["snapshot"]["print"]["mc_percent"] == 53

    def test_increment_without_sequence_id_accepted(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        result = merger.merge(_increment(None, mc_percent=52))
        assert result.applied is True
        assert merger.state["snapshot"]["print"]["mc_percent"] == 52
        # max_sequence_id 保持不变（无法跟踪）
        assert merger.state["max_sequence_id"] == 1


class TestOutOfOrderThenFullReset:
    def test_full_snapshot_resets_tracking(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        merger.merge(_increment(7, mc_percent=60))
        # 乱序增量被丢弃
        assert merger.merge(_increment(6, mc_percent=59)).dropped is True

        # 重连 pushall：全量快照 sequence_id 更小也一律接受并重置
        fresh = _full_payload()
        fresh["print"]["sequence_id"] = "1"
        fresh["print"]["mc_percent"] = 0
        result = merger.merge(fresh)
        assert result.is_full is True
        assert result.applied is True
        assert merger.state["snapshot"]["print"]["mc_percent"] == 0
        assert merger.state["max_sequence_id"] == 1
        assert merger.state["dropped_count"] == 0

        # 重置后的小 sequence_id 增量正常接受
        inc = merger.merge(_increment(2, mc_percent=5))
        assert inc.applied is True
        assert merger.state["snapshot"]["print"]["mc_percent"] == 5

    def test_increment_before_any_full(self) -> None:
        """未见过全量时的增量也接受（合并进空快照），后续全量覆盖。"""
        merger = PrinterStateMerger()
        result = merger.merge(_increment(3, mc_percent=40))
        assert result.applied is True
        assert merger.state["snapshot"]["print"]["mc_percent"] == 40
        merger.merge(_full_payload())
        assert merger.state["snapshot"]["print"]["mc_percent"] == 50


class TestHmsAndUnknownFields:
    def test_hms_list_replaced_wholesale(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        new_hms = [{"attr": 1285, "code": 32785}, {"attr": 1795, "code": 32786}]
        result = merger.merge(_increment(2, hms=new_hms))
        assert result.snapshot["print"]["hms"] == new_hms

        # 故障清空：空列表整体替换，不残留
        result = merger.merge(_increment(3, hms=[]))
        assert result.snapshot["print"]["hms"] == []

    def test_unknown_fields_preserved_and_merged(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        # 增量未提及 custom_vendor_key / lights_report → 保留
        result = merger.merge(_increment(2, mc_percent=52))
        snap = result.snapshot["print"]
        assert snap["custom_vendor_key"] == {"firmware": "01.09.00.00"}
        assert snap["lights_report"] == [{"node": "chamber_light", "mode": "on"}]
        # 顶层未知字段也保留
        assert result.snapshot["print"].get("home_flag") is None

        # 未知嵌套 dict 字段递归合并
        result = merger.merge(_increment(3, custom_vendor_key={"build": "2024"}))
        assert result.snapshot["print"]["custom_vendor_key"] == {
            "firmware": "01.09.00.00",
            "build": "2024",
        }

    def test_lights_and_filament_lists_replaced(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        result = merger.merge(
            _increment(
                2,
                lights_report=[
                    {"node": "chamber_light", "mode": "off"},
                    {"node": "work_light", "mode": "on"},
                ],
                filament=[{"tray_id": "0", "used_g": 1.2}],
            )
        )
        snap = result.snapshot["print"]
        assert snap["lights_report"] == [
            {"node": "chamber_light", "mode": "off"},
            {"node": "work_light", "mode": "on"},
        ]
        assert snap["filament"] == [{"tray_id": "0", "used_g": 1.2}]


class TestResetAndNonPrintPayload:
    def test_reset_clears_state(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        merger.merge(_increment(2, mc_percent=51))
        merger.reset()
        assert merger.state == new_state()
        assert merger.dropped_count == 0
        # reset 后旧 sequence_id 的增量照常接受（快照从空开始）
        result = merger.merge(_increment(1, mc_percent=30))
        assert result.applied is True
        assert merger.state["snapshot"]["print"]["mc_percent"] == 30

    def test_non_print_payload_passthrough(self) -> None:
        merger = PrinterStateMerger()
        merger.merge(_full_payload())
        before = merger.state["snapshot"]
        result = merger.merge({"info": {"command": "pushall", "result": "ok"}})
        assert result.applied is False
        assert result.is_full is False
        assert result.snapshot is None
        # 合并状态不受影响
        assert merger.state["snapshot"] is before

    def test_merge_payload_ignores_non_dict(self) -> None:
        state = new_state()
        out, is_full = merge_payload(state, "not-a-dict")  # type: ignore[arg-type]
        assert out is state
        assert is_full is False
