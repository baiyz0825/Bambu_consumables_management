"""A1 真机空闲态脱敏 fixtures 的回归测试。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from collector.main import _normalize_event_from_payload, _state_signature
from collector.state_merger import PrinterStateMerger

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sample_mqtt.py"
_spec = importlib.util.spec_from_file_location("sample_mqtt", _SCRIPT)
sample_mqtt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sample_mqtt)


def _load(name: str) -> dict:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


def test_real_idle_snapshot_normalizes_verified_fields() -> None:
    rec = _load("mqtt_idle_snapshot.json")
    merger = PrinterStateMerger()
    merged = merger.merge(rec["payload"])
    assert merged.applied and merged.is_full
    assert merged.snapshot is not None
    assert "printer" not in merged.snapshot["print"]

    n = _normalize_event_from_payload(merged.snapshot)
    assert n is not None
    assert n["gcode_state"] == "IDLE"
    assert n["stage"] == "idle"
    assert n["stage_source"] == "gcode_state"
    assert n["home_flag"] == 862799256
    assert n["mc_print_stage"] == 1
    assert n["stg_cur"] == 0
    assert n["lights"] == {"chamber_light": "off"}
    assert n["print_type"] == "idle"
    assert len(n["ams_trays"]) == 4
    assert n["ams_trays"][0]["color"] == "F6DA5AFF"


def test_idle_heartbeat_keeps_signature_and_light_increment_changes_it() -> None:
    snapshot = _load("mqtt_idle_snapshot.json")["payload"]
    heartbeat = _load("mqtt_idle_increment.json")["payload"]
    light_on = _load("mqtt_idle_light_increment.json")["payload"]

    merger = PrinterStateMerger()
    merger.merge(snapshot)
    n0 = _normalize_event_from_payload(merger.state["snapshot"])
    assert n0 is not None
    sig0 = _state_signature(n0)

    hb = merger.merge(heartbeat)
    assert hb.applied and not hb.is_full
    n1 = _normalize_event_from_payload(merger.state["snapshot"])
    assert n1 is not None
    assert _state_signature(n1) == sig0

    changed = merger.merge(light_on)
    assert changed.applied and not changed.is_full
    n2 = _normalize_event_from_payload(merger.state["snapshot"])
    assert n2 is not None
    assert n2["lights"] == {"chamber_light": "on"}
    assert _state_signature(n2) != sig0


def test_sampler_summary_counts_nested_print_msg(tmp_path: Path) -> None:
    records = [
        _load("mqtt_idle_snapshot.json"),
        _load("mqtt_idle_increment.json"),
        _load("mqtt_idle_light_increment.json"),
    ]
    out = tmp_path / "idle.jsonl"
    out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")

    stats = sample_mqtt._summarize(out, "SERI****AL")

    assert stats["total"] == 3
    assert stats["msg0"] == 1
    assert stats["msg1"] == 2
    assert stats["home_flag"] == ["862799256"]
    assert stats["lights"] == ["chamber_light=off", "chamber_light=on"]
