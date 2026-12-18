"""T1-4 SSE 轻量事件总线（app/services/event_bus.py）的测试。

覆盖：
- 订阅 → 写入新事件 → 1s 内收到 fan-out 推送（watcher 间隔 0.05s，避免真实长 sleep）；
- 最后一个订阅者断开后 watcher 任务被取消（无泄漏）；
- 多订阅者 fan-out：各自恰好收到一次；
- 无事件 / 重复版本（max(id) 未变）不推送；迟到的订阅者不重放旧事件；
- "任一打印机变化"全局 watcher：变化时发信号，最后一个订阅者离开后取消；
- 单打印机 SSE 端点集成：新事件落地后 <1s 推送第二帧，断开时 watcher 被取消。

DB 用内存 SQLite（StaticPool），不触碰真实 ``data/consumables.db``。
不依赖 pytest-asyncio：各测试用 ``asyncio.run`` 驱动协程。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.models.normalized_event import NormalizedEvent
from app.db.models.printer import Printer
from app.services.event_bus import PrinterEventBus

UTC = timezone.utc

# watcher 轮询间隔（测试用短间隔，真实默认 0.2s 由 settings 控制）
TEST_INTERVAL_S = 0.05
# 留给 watcher 完成启动基线查询（max(id) 快照）的时间
SETTLE_S = 0.1


def _make_maker() -> tuple[async_sessionmaker, object]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession), engine


def _ts() -> datetime:
    return datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)


async def _seed_printer(session: AsyncSession) -> Printer:
    printer = Printer(
        ip="192.168.1.50",
        serial="SERIAL-BUS",
        alias="X1C",
        model="X1C",
        lan_access_code_enc="enc",
        status="online",
        link_used="lan",
    )
    session.add(printer)
    await session.commit()
    return printer


async def _insert_event(
    maker: async_sessionmaker, printer_id, event_id: str
) -> NormalizedEvent:
    async with maker() as session:
        ev = NormalizedEvent(
            event_id=event_id,
            printer_id=printer_id,
            type="PrintProgress",
            occurred_at=_ts(),
            data_json={"gcode_state": "RUNNING", "mc_percent": 50},
            created_at=datetime.now(UTC),
        )
        session.add(ev)
        await session.commit()
        return ev


class TestPrinterWatcherLifecycle:
    def test_new_event_pushed_within_1s(self) -> None:
        """订阅 → 写入新事件 → 1s 内收到 fan-out（完整 payload）。"""

        async def scenario() -> dict:
            maker, engine = _make_maker()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                bus = PrinterEventBus(session_factory=maker, interval_s=TEST_INTERVAL_S)
                async with maker() as session:
                    printer = await _seed_printer(session)
                async with bus.printer_subscription(printer.id) as queue:
                    await asyncio.sleep(SETTLE_S)  # 让 watcher 建立基线
                    t0 = time.monotonic()
                    await _insert_event(maker, printer.id, "evt-2")
                    payload = await asyncio.wait_for(queue.get(), timeout=1.0)
                    elapsed = time.monotonic() - t0
                # 断开（finally 取消 watcher）后无泄漏
                assert bus.watcher_count() == 0
                return {**payload, "elapsed": elapsed}
            finally:
                await engine.dispose()

        payload = asyncio.run(scenario())
        assert payload["event_id"] == "evt-2"
        assert payload["type"] == "PrintProgress"
        assert payload["data"]["mc_percent"] == 50
        assert payload["read_at"] is not None
        assert payload["elapsed"] < 1.0

    def test_watcher_cancelled_when_last_subscriber_leaves(self) -> None:
        """最后一个订阅者断开后，watcher 任务被取消（无任务泄漏）。"""

        async def scenario() -> None:
            maker, engine = _make_maker()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                bus = PrinterEventBus(session_factory=maker, interval_s=TEST_INTERVAL_S)
                async with maker() as session:
                    printer = await _seed_printer(session)
                assert bus.watcher_count() == 0
                async with bus.printer_subscription(printer.id) as queue:
                    assert bus.watcher_count() == 1
                    assert bus.subscriber_count(printer.id) == 1
                    task = bus.get_watcher(printer.id)
                    assert task is not None and not task.done()
                # 退出订阅上下文：watcher 应被取消
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                assert task.cancelled()
                assert bus.watcher_count() == 0
                assert bus.get_watcher(printer.id) is None
                # 事件循环里不应残留 event-bus 任务
                leftover = [
                    t for t in asyncio.all_tasks()
                    if t.get_name().startswith("event-bus-")
                ]
                assert leftover == []
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_two_subscribers_keep_one_watcher(self) -> None:
        """第二个订阅者加入不新增 watcher；其离开也不停掉 watcher。"""

        async def scenario() -> None:
            maker, engine = _make_maker()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                bus = PrinterEventBus(session_factory=maker, interval_s=TEST_INTERVAL_S)
                async with maker() as session:
                    printer = await _seed_printer(session)
                async with bus.printer_subscription(printer.id) as _q1:
                    task1 = bus.get_watcher(printer.id)
                    async with bus.printer_subscription(printer.id) as _q2:
                        assert bus.watcher_count() == 1
                        assert bus.get_watcher(printer.id) is task1
                    # q2 离开，q1 仍在：watcher 保持运行
                    assert bus.watcher_count() == 1
                    assert not task1.done()
                    assert bus.subscriber_count(printer.id) == 1
                assert bus.watcher_count() == 0
            finally:
                await engine.dispose()

        asyncio.run(scenario())


class TestFanOutAndDedup:
    def test_fan_out_each_subscriber_exactly_once(self) -> None:
        """同打印机多订阅者：各收到一次同一事件，且无重复推送。"""

        async def scenario() -> None:
            maker, engine = _make_maker()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                bus = PrinterEventBus(session_factory=maker, interval_s=TEST_INTERVAL_S)
                async with maker() as session:
                    printer = await _seed_printer(session)
                async with (
                    bus.printer_subscription(printer.id) as q1,
                    bus.printer_subscription(printer.id) as q2,
                ):
                    await asyncio.sleep(SETTLE_S)
                    await _insert_event(maker, printer.id, "evt-2")
                    p1 = await asyncio.wait_for(q1.get(), timeout=1.0)
                    p2 = await asyncio.wait_for(q2.get(), timeout=1.0)
                    assert p1["event_id"] == p2["event_id"] == "evt-2"
                    # 无新事件：不再有重复推送
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(q1.get(), timeout=0.3)
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(q2.get(), timeout=0.3)
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_no_push_without_new_events(self) -> None:
        """无事件 / 重复版本（max(id) 未变）不推送。"""

        async def scenario() -> None:
            maker, engine = _make_maker()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                bus = PrinterEventBus(session_factory=maker, interval_s=TEST_INTERVAL_S)
                async with maker() as session:
                    printer = await _seed_printer(session)
                async with bus.printer_subscription(printer.id) as queue:
                    await asyncio.sleep(SETTLE_S)
                    # 库里没有任何事件：不推送
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(queue.get(), timeout=0.3)
                    # 新事件 → 推送一次
                    await _insert_event(maker, printer.id, "evt-2")
                    payload = await asyncio.wait_for(queue.get(), timeout=1.0)
                    assert payload["event_id"] == "evt-2"
                    # 版本未变：不再推送
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(queue.get(), timeout=0.3)
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_late_subscriber_no_replay(self) -> None:
        """新加入的订阅者以当前最新 id 为基线，不重放已存在的事件。"""

        async def scenario() -> None:
            maker, engine = _make_maker()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                bus = PrinterEventBus(session_factory=maker, interval_s=TEST_INTERVAL_S)
                async with maker() as session:
                    printer = await _seed_printer(session)
                await _insert_event(maker, printer.id, "evt-1")
                async with bus.printer_subscription(printer.id) as queue:
                    await asyncio.sleep(SETTLE_S)
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(queue.get(), timeout=0.3)
            finally:
                await engine.dispose()

        asyncio.run(scenario())


class TestAnyWatcher:
    def test_any_subscription_signals_on_change(self) -> None:
        """任一打印机有新事件 → 收到信号；最后订阅者离开 → watcher 取消。"""

        async def scenario() -> None:
            maker, engine = _make_maker()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                bus = PrinterEventBus(session_factory=maker, interval_s=TEST_INTERVAL_S)
                async with maker() as session:
                    printer = await _seed_printer(session)
                assert not bus.any_watcher_running()
                async with bus.any_subscription() as queue:
                    assert bus.any_watcher_running()
                    await asyncio.sleep(SETTLE_S)
                    await _insert_event(maker, printer.id, "evt-2")
                    signal = await asyncio.wait_for(queue.get(), timeout=1.0)
                    assert isinstance(signal["global_max_id"], int)
                    # 无新事件：无更多信号
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(queue.get(), timeout=0.3)
                # 退出订阅：全局 watcher 取消
                await asyncio.sleep(0)
                assert not bus.any_watcher_running()
            finally:
                await engine.dispose()

        asyncio.run(scenario())


class TestSSEEndpointIntegration:
    def test_printer_sse_pushes_new_event_within_1s(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """端点集成：首帧后写入新事件，第二帧 <1s 内到达；断开无泄漏。"""
        import app.api.routers.realtime as rt

        async def scenario() -> tuple[str, str, float]:
            maker, engine = _make_maker()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                bus = PrinterEventBus(session_factory=maker, interval_s=TEST_INTERVAL_S)
                monkeypatch.setattr(rt, "bus", bus)
                async with maker() as session:
                    printer = await _seed_printer(session)
                await _insert_event(maker, printer.id, "evt-1")
                db_session = maker()
                try:
                    resp = await rt.sse_printer(printer.id, db_session)
                    agen = resp.body_iterator
                    first = json.loads(_parse_sse(await anext(agen))["data"])
                    assert first["event_id"] == "evt-1"
                    task = bus.get_watcher(printer.id)
                    assert task is not None
                    await asyncio.sleep(SETTLE_S)
                    t0 = time.monotonic()
                    await _insert_event(maker, printer.id, "evt-2")
                    second = json.loads(_parse_sse(await asyncio.wait_for(anext(agen), timeout=1.0))["data"])
                    elapsed = time.monotonic() - t0
                    await agen.aclose()
                finally:
                    await db_session.close()
                # 断开后 watcher 被取消
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                assert task.cancelled()
                assert bus.watcher_count() == 0
                return first["event_id"], second["event_id"], elapsed
            finally:
                await engine.dispose()

        first_event_id, second_event_id, elapsed = asyncio.run(scenario())
        assert first_event_id == "evt-1"
        assert second_event_id == "evt-2"
        assert elapsed < 1.0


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
