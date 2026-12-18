"""T1-3 实时接口新鲜度与统一返回结构的测试。

覆盖：
- ``app.schemas.realtime.build_realtime_status``：统一 payload 字段映射
  （样例 dict 采用 collector ``collector/normalize.py`` 归一化输出的结构）、
  缺失字段为 null、age_s/stale 计算（注入固定 now / monkeypatch 阈值）、
  无事件状态（read_at/age_s=None, stale=True）；
- ``/realtime/printers`` 与 ``/realtime/printers/{id}`` SSE 首帧：
  旧字段保留 + 新字段（read_at/age_s/stale、统一状态字段）存在。

DB 用内存 SQLite（StaticPool），不触碰真实 ``data/consumables.db``。
不依赖 pytest-asyncio：各测试用 ``asyncio.run`` 驱动协程。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.base import Base
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.models.normalized_event import NormalizedEvent
from app.db.models.printer import Printer
from app.schemas.realtime import build_realtime_status, compute_freshness
from app.services.event_bus import PrinterEventBus

UTC = timezone.utc


def _bind_bus(monkeypatch: pytest.MonkeyPatch, maker: async_sessionmaker) -> PrinterEventBus:
    """T1-4：把 realtime 路由的模块级事件总线替换为绑定内存库的实例。

    否则 watcher 会用应用级 ``async_session_factory`` 去轮询真实
    ``data/consumables.db``。
    """
    import app.api.routers.realtime as rt

    bus = PrinterEventBus(session_factory=maker, interval_s=0.05)
    monkeypatch.setattr(rt, "bus", bus)
    return bus


# ---------------------------------------------------------------------------
# 样例：collector normalize.normalize_event_from_payload 的输出结构（硬编码）
# ---------------------------------------------------------------------------

SAMPLE_NORMALIZED_DATA: dict = {
    # —— 基础状态 ——
    "gcode_state": "RUNNING",
    "progress": 42,
    "mc_percent": 42,
    "mc_remaining_time": 30,  # 单位约等于分钟（docs/真机遥测字段.md）
    "gcode_start_time": 1730000000,
    "gcode_file": "benchy.gcode.3mf",
    "task_id": 1001,
    "subtask_id": 2002,
    "subtask_name": "benchy",
    "print_type": 0,
    "s_obj": ["1", "3"],
    # —— 温度 ——
    "nozzle_temper": 220.5,
    "nozzle_target_temper": 220.0,
    "bed_temper": 50.1,
    "bed_target_temper": 60.0,
    "chamber_temper": 28.0,
    # —— 层 / 阶段 ——
    "layer_num": 12,
    "total_layer_num": 175,
    "mc_print_stage": 0,
    "mc_print_sub_stage": 1,
    "mc_print_line_number": 0,
    "stg_cur": 0,
    "stg": None,
    # —— 风扇 / 灯 / 速度 ——
    "cooling_fan_speed": 10,
    "big_fan1_speed": 8,
    "big_fan2_speed": 0,
    "heatbreak_fan_speed": 3,
    "lights": {"chamber_light": "on", "work_light": "off"},
    "spd_lvl": 1,
    "spd_mag": 100,
    # —— 故障 ——
    "hms": [
        {"attr": 1795, "code": 32786, "ecode": "07038012", "module": "07", "action": 0, "timestamp": 1000}
    ],
    "print_error": 0,
    "fail_reason": None,
    "home_flag": 1,
    # —— AMS ——
    "tray_now": 1,
    "tray_pre": None,
    "tray_tar": None,
    "ams_trays": [
        {"id": 1, "type": "PLA", "color": "#FFFFFF", "remain": 50, "tag_uid": None, "tray_uuid": None, "tray_id_name": None},
        {"id": 2, "type": "PETG", "color": "#000000", "remain": 80, "tag_uid": None, "tray_uuid": None, "tray_id_name": None},
    ],
    "filament": [],
    # —— 语义阶段（T1-2c）——
    "stage": "printing",
    "stage_raw": {"gcode_state": "RUNNING", "mc_print_stage": 0},
    "stage_source": "gcode_state",
}


# ---------------------------------------------------------------------------
# build_realtime_status 纯函数测试
# ---------------------------------------------------------------------------


class TestBuildRealtimeStatus:
    def test_full_mapping(self) -> None:
        read_at = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
        now = read_at + timedelta(seconds=2.5)
        status = build_realtime_status(
            SAMPLE_NORMALIZED_DATA, read_at=read_at, now=now, stale_threshold_s=10.0
        )
        payload = status.model_dump(mode="json")

        assert payload["state"] == "RUNNING"
        assert payload["progress_percent"] == 42
        assert payload["remaining_minutes"] == 30.0
        assert payload["layer"] == {"current": 12, "total": 175}
        assert payload["temps"] == {
            "nozzle": 220.5,
            "nozzle_target": 220.0,
            "bed": 50.1,
            "bed_target": 60.0,
            "chamber": 28.0,
        }
        assert payload["fans"] == {
            "cooling": 10,
            "big_fan1": 8,
            "big_fan2": 0,
            "heatbreak": 3,
        }
        assert payload["lights"] == {"chamber_light": "on", "work_light": "off"}
        assert len(payload["ams_trays"]) == 2
        assert payload["ams_trays"][0]["type"] == "PLA"
        assert payload["active_slot"] == 1
        assert payload["skipped_objects"] == ["1", "3"]
        assert payload["hms"][0]["ecode"] == "07038012"
        assert payload["errors"] == {"print_error": 0, "fail_reason": None}
        assert payload["gcode_file"] == "benchy.gcode.3mf"
        assert payload["subtask_name"] == "benchy"
        assert payload["job"]["gcode_file"] == "benchy.gcode.3mf"
        assert payload["job"]["task_id"] == 1001
        assert payload["job"]["subtask_id"] == 2002
        assert payload["job"]["gcode_start_time"] == 1730000000
        assert payload["stage"] == "printing"
        assert payload["stage_source"] == "gcode_state"
        assert payload["stage_raw"] == {"gcode_state": "RUNNING", "mc_print_stage": 0}
        # 新鲜度
        assert payload["read_at"] == "2026-12-18T12:00:00+00:00"
        assert payload["age_s"] == pytest.approx(2.5)
        assert payload["stale"] is False

    def test_missing_fields_are_null(self) -> None:
        status = build_realtime_status(
            {}, read_at=datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
        )
        payload = status.model_dump(mode="json")
        for key in (
            "state",
            "progress_percent",
            "remaining_minutes",
            "gcode_file",
            "subtask_name",
            "stage",
            "stage_raw",
            "stage_source",
            "active_slot",
            "skipped_objects",
        ):
            assert payload[key] is None, key
        assert payload["layer"] == {"current": None, "total": None}
        assert payload["temps"]["nozzle"] is None
        assert payload["temps"]["nozzle_target"] is None
        assert payload["fans"]["cooling"] is None
        assert payload["errors"]["print_error"] is None
        assert payload["lights"] == {}
        assert payload["ams_trays"] == []
        assert payload["hms"] == []

    def test_non_dict_data_treated_as_empty(self) -> None:
        status = build_realtime_status(None, read_at=None)  # type: ignore[arg-type]
        assert status.read_at is None
        assert status.age_s is None
        assert status.stale is True

    def test_progress_falls_back_to_progress_key(self) -> None:
        data = dict(SAMPLE_NORMALIZED_DATA)
        data.pop("mc_percent")
        data["progress"] = 77
        status = build_realtime_status(data, read_at=None)
        assert status.progress_percent == 77

    def test_age_and_stale_with_fake_now(self) -> None:
        read_at = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
        # age 15s > 默认阈值 10s → stale
        status = build_realtime_status(
            SAMPLE_NORMALIZED_DATA,
            read_at=read_at,
            now=read_at + timedelta(seconds=15),
        )
        assert status.age_s == pytest.approx(15.0)
        assert status.stale is True
        # 阈值可覆盖
        status2 = build_realtime_status(
            SAMPLE_NORMALIZED_DATA,
            read_at=read_at,
            now=read_at + timedelta(seconds=15),
            stale_threshold_s=20.0,
        )
        assert status2.stale is False
        # 阈值边界：等于阈值不算 stale
        status3 = build_realtime_status(
            SAMPLE_NORMALIZED_DATA,
            read_at=read_at,
            now=read_at + timedelta(seconds=10),
        )
        assert status3.stale is False

    def test_settings_threshold_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        read_at = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
        monkeypatch.setattr(settings, "stale_threshold_s", 30.0)
        status = build_realtime_status(
            SAMPLE_NORMALIZED_DATA, read_at=read_at, now=read_at + timedelta(seconds=15)
        )
        assert status.stale is False
        monkeypatch.setattr(settings, "stale_threshold_s", 5.0)
        status2 = build_realtime_status(
            SAMPLE_NORMALIZED_DATA, read_at=read_at, now=read_at + timedelta(seconds=6)
        )
        assert status2.stale is True

    def test_naive_read_at_treated_as_utc(self) -> None:
        # SQLite 存储口径：naive UTC；读出应视为 UTC 而非本地时区
        naive_read_at = datetime(2026, 12, 18, 12, 0, 0)  # naive
        now = datetime(2026, 12, 18, 12, 0, 3, tzinfo=UTC)
        status = build_realtime_status(SAMPLE_NORMALIZED_DATA, read_at=naive_read_at, now=now)
        assert status.age_s == pytest.approx(3.0)
        assert status.stale is False
        assert status.read_at == "2026-12-18T12:00:00+00:00"


class TestComputeFreshness:
    def test_no_event(self) -> None:
        assert compute_freshness(None) == (None, None, True)

    def test_values(self) -> None:
        read_at = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
        iso, age_s, stale = compute_freshness(read_at, now=read_at + timedelta(seconds=1.25))
        assert iso == "2026-12-18T12:00:00+00:00"
        assert age_s == pytest.approx(1.25)
        assert stale is False


# ---------------------------------------------------------------------------
# SSE 接口测试（内存 SQLite，驱动路由的 async generator 取首帧）
# ---------------------------------------------------------------------------


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


class TestSSEEndpoints:
    def _make_engine(self):
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        return engine

    async def _seed(self, session: AsyncSession) -> tuple[Printer, Printer, NormalizedEvent]:
        printer = Printer(
            ip="192.168.1.50",
            serial="SERIAL-1",
            alias="X1C",
            model="X1C",
            lan_access_code_enc="enc",
            status="online",
            link_used="lan",
        )
        printer_no_event = Printer(
            ip="192.168.1.51",
            serial="SERIAL-2",
            alias="P1S",
            model="P1S",
            lan_access_code_enc="enc",
            status="unknown",
            link_used="unknown",
        )
        session.add_all([printer, printer_no_event])
        await session.flush()
        event = NormalizedEvent(
            event_id="evt-1",
            printer_id=printer.id,
            type="PrintProgress",
            occurred_at=datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC),
            data_json=SAMPLE_NORMALIZED_DATA,
            created_at=datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC),
        )
        session.add(event)
        await session.commit()
        return printer, printer_no_event, event

    def test_printer_sse_first_frame(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def scenario() -> dict:
            engine = self._make_engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                _bind_bus(monkeypatch, maker)
                async with maker() as session:
                    printer, _no_event, _ev = await self._seed(session)
                    from app.api.routers.realtime import sse_printer

                    # 路由是 async def 返回 StreamingResponse；SSE 帧序列在 body_iterator 里
                    resp = await sse_printer(printer.id, session)
                    agen = resp.body_iterator
                    frame = await anext(agen)
                    await agen.aclose()
                    return json.loads(_parse_sse(frame)["data"])
            finally:
                await engine.dispose()

        payload = asyncio.run(scenario())
        # 旧字段保留
        assert payload["printer_id"] is not None
        assert payload["type"] == "PrintProgress"
        assert payload["event_id"] == "evt-1"
        assert payload["occurred_at"] == "2020-01-01T00:00:00+00:00"
        assert payload["data"]["gcode_state"] == "RUNNING"
        # 统一状态字段（首帧包含新字段）
        assert payload["state"] == "RUNNING"
        assert payload["progress_percent"] == 42
        assert payload["layer"] == {"current": 12, "total": 175}
        assert payload["temps"]["nozzle"] == 220.5
        assert payload["active_slot"] == 1
        assert payload["stage"] == "printing"
        # 新鲜度三件套
        assert payload["read_at"] == "2020-01-01T00:00:00+00:00"
        assert payload["age_s"] is not None and payload["age_s"] > 0
        assert payload["stale"] is True  # 2020 年的旧事件，相对真实 now 必然超阈值

    def test_printers_list_first_frame(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def scenario() -> dict:
            engine = self._make_engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                _bind_bus(monkeypatch, maker)
                async with maker() as session:
                    printer, printer_no_event, _ev = await self._seed(session)
                    from app.api.routers.realtime import sse_printers

                    resp = await sse_printers(session)
                    agen = resp.body_iterator
                    frame = await anext(agen)
                    await agen.aclose()
                    return json.loads(_parse_sse(frame)["data"]), str(printer.id), str(printer_no_event.id)
            finally:
                await engine.dispose()

        payload, with_event_id, no_event_id = asyncio.run(scenario())
        assert payload["ts"] is not None
        by_id = {p["id"]: p for p in payload["printers"]}
        assert with_event_id in by_id and no_event_id in by_id

        p_with = by_id[with_event_id]
        # 旧字段保留
        assert p_with["serial"] == "SERIAL-1"
        assert p_with["alias"] == "X1C"
        assert p_with["status"] == "online"
        assert p_with["last_seen"] is None
        # 新鲜度三件套
        assert p_with["read_at"] == "2020-01-01T00:00:00+00:00"
        assert p_with["age_s"] is not None and p_with["age_s"] > 0
        assert p_with["stale"] is True

        # 无事件的打印机：read_at/age_s 为 None，stale 恒为 True
        p_without = by_id[no_event_id]
        assert p_without["read_at"] is None
        assert p_without["age_s"] is None
        assert p_without["stale"] is True

    def test_printer_sse_stale_transition_triggers_push(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """同一事件下 stale 翻转（false→true）也会推送新帧，新鲜度可被观察到。"""
        # 阈值调小（0.5s），避免测试阻塞 ~10s
        monkeypatch.setattr(settings, "stale_threshold_s", 0.5)

        async def scenario() -> tuple[dict, dict]:
            engine = self._make_engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                _bind_bus(monkeypatch, maker)
                async with maker() as session:
                    printer, _no_event, _ev = await self._seed(session)
                    from app.api.routers.realtime import sse_printer

                    # 把事件时间改成"刚刚"，使首帧 stale=False
                    ev = (await session.execute(select(NormalizedEvent))).scalars().first()
                    ev.created_at = datetime.now(UTC)
                    ev.occurred_at = ev.created_at
                    await session.commit()

                    agen = (await sse_printer(printer.id, session)).body_iterator
                    first = json.loads(_parse_sse(await anext(agen))["data"])
                    assert first["stale"] is False
                    # 不产生新事件，等 stale 翻转后应推送第二帧
                    second = json.loads(_parse_sse(await anext(agen))["data"])
                    await agen.aclose()
                    return first, second
            finally:
                await engine.dispose()

        first, second = asyncio.run(scenario())
        assert first["event_id"] == second["event_id"] == "evt-1"
        assert first["stale"] is False
        assert second["stale"] is True
        assert second["age_s"] > first["age_s"]


# ---------------------------------------------------------------------------
# 工具：解析 SSE 帧
# ---------------------------------------------------------------------------


def _parse_sse(frame: str) -> dict:
    """解析 ``event: X\\ndata: {...}\\n\\n``，返回 {"event":..., "data":...}。"""
    event = None
    data = None
    for line in frame.strip().splitlines():
        if line.startswith("event: "):
            event = line.removeprefix("event: ").strip()
        elif line.startswith("data: "):
            data = line.removeprefix("data: ").strip()
    if data is None:
        raise AssertionError(f"no data line in SSE frame: {frame!r}")
    return {"event": event, "data": data}
