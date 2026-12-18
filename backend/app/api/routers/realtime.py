from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.db.models.normalized_event import NormalizedEvent
from app.db.models.printer import Printer
from app.schemas.realtime import PrinterRealtimeStatus, build_realtime_status, compute_freshness
from app.services.event_bus import PrinterEventBus


router = APIRouter(prefix="/realtime", tags=["realtime"])

# T1-4：模块级事件总线（每打印机共享 watcher，见 app/services/event_bus.py）。
# 测试通过 monkeypatch 替换为绑定内存库的实例。
bus = PrinterEventBus()

# 列表端点兜底全量重查周期：每 N 个 1s tick 重查一次 printer 表 +
# 最新事件映射，覆盖 printer 表自身字段变化（status/last_seen/增删）。
# 事件变化由 any-watcher 信号实时触发重查（≈0.2s 内）。
LIST_FULL_REQUERY_TICKS = 5

# 单打印机端点 stale 翻转重算周期（秒）：1s timer，纯内存重算，不查库。
PRINTER_STALE_RECHECK_S = 1.0


def _sse(data: dict, event: str | None = None) -> str:
    lines = []
    if event:
        lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")
    return "\n".join(lines) + "\n\n"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def _latest_events_by_printer(
    db: AsyncSession,
) -> dict[UUID, NormalizedEvent]:
    """每台打印机最新一条 normalized event（id 单调递增，max(id) 即最新）。"""
    rows = (
        await db.execute(
            select(NormalizedEvent).where(
                NormalizedEvent.id.in_(
                    select(func.max(NormalizedEvent.id)).group_by(NormalizedEvent.printer_id)
                )
            )
        )
    ).scalars().all()
    return {ev.printer_id: ev for ev in rows}


def _event_to_payload(ev: NormalizedEvent) -> dict:
    """DB 行 → event_bus fan-out payload 同构 dict（``read_at`` 口径一致）。"""
    return {
        "event_id": ev.event_id,
        "type": ev.type,
        "occurred_at": ev.occurred_at,
        "data": ev.data_json if isinstance(ev.data_json, dict) else {},
        "read_at": ev.created_at if ev.created_at else ev.occurred_at,
    }


async def _latest_event_payload(db: AsyncSession, printer_id: UUID) -> dict | None:
    """该打印机最新一条事件（max(id) 口径，与列表端点/事件总线一致）。"""
    ev = (
        await db.execute(
            select(NormalizedEvent)
            .where(NormalizedEvent.printer_id == printer_id)
            .order_by(NormalizedEvent.id.desc())
            .limit(1)
        )
    ).scalars().first()
    return _event_to_payload(ev) if ev is not None else None


def _printer_frame(printer_id: UUID, payload: dict, now: datetime) -> tuple[dict, PrinterRealtimeStatus]:
    """事件 payload → SSE 帧 + 统一状态（T1-3 字段全部保留）。"""
    status = build_realtime_status(payload["data"], read_at=payload["read_at"], now=now)
    frame = {
        # —— 旧字段（向后兼容，保持原键名）——
        "printer_id": str(printer_id),
        "type": payload["type"],
        "event_id": payload["event_id"],
        "occurred_at": payload["occurred_at"].isoformat(),
        "data": payload["data"],
    }
    # —— T1-3 统一状态字段（顶层扁平展开，含 read_at/age_s/stale）——
    frame.update(status.model_dump(mode="json"))
    return frame, status


async def _list_snapshot(db: AsyncSession) -> list[dict]:
    """列表端点全量快照：printer 行字段 + 每台打印机最新事件 read_at。

    ``read_at`` 保留 datetime 原值，每秒新鲜度重算时按真实 now 重新计算，
    不再查库。
    """
    printers = (await db.execute(select(Printer).order_by(Printer.created_at.desc()))).scalars().all()
    events = await _latest_events_by_printer(db)
    snapshot: list[dict] = []
    for p in printers:
        ev = events.get(p.id)
        read_at = ev.created_at if (ev is not None and ev.created_at) else (ev.occurred_at if ev else None)
        snapshot.append(
            {
                "id": str(p.id),
                "ip": p.ip,
                "serial": p.serial,
                "alias": p.alias,
                "model": p.model,
                "status": p.status,
                "link_used": p.link_used,
                "last_seen": p.last_seen.isoformat() if p.last_seen else None,
                "read_at": read_at,
            }
        )
    return snapshot


def _list_payload(snapshot: list[dict], now: datetime) -> dict:
    """快照 + 当前时刻 → 列表 payload（新鲜度三件套每秒内存重算）。"""
    printers_payload = []
    for entry in snapshot:
        read_at_iso, age_s, stale = compute_freshness(entry["read_at"], now=now)
        printers_payload.append(
            {
                "id": entry["id"],
                "ip": entry["ip"],
                "serial": entry["serial"],
                "alias": entry["alias"],
                "model": entry["model"],
                "status": entry["status"],
                "link_used": entry["link_used"],
                "last_seen": entry["last_seen"],
                # 新鲜度三件套
                "read_at": read_at_iso,
                "age_s": age_s,
                "stale": stale,
            }
        )
    return {
        "ts": now.replace(tzinfo=None).isoformat(),
        "printers": printers_payload,
    }


@router.get("/printers")
async def sse_printers(db: AsyncSession = Depends(get_db)) -> StreamingResponse:
    """打印机列表 SSE（T1-4：事件驱动 + 每秒内存新鲜度重算）。

    - 首帧：立即查询 DB 推送（与旧实现一致）；
    - 之后：任一打印机有新事件时（any-watcher 信号，≈0.2s 内）重查 DB 并推送；
      每 1s timer 仅在内存中重算新鲜度三件套（stale 翻转也会推送）；
      每 ``LIST_FULL_REQUERY_TICKS`` 个 tick 兜底全量重查，捕捉 printer 表
      自身变化。
    """
    async def gen() -> AsyncIterator[str]:
        last: str | None = None
        snapshot = await _list_snapshot(db)
        ticks_since_query = 0
        async with bus.any_subscription() as wake_queue:
            while True:
                now = _now_utc()
                payload = _list_payload(snapshot, now)
                s = json.dumps(payload, sort_keys=True, ensure_ascii=False)
                if s != last:
                    last = s
                    yield _sse(payload, event="printers")
                try:
                    await asyncio.wait_for(wake_queue.get(), timeout=1.0)
                    need_query = True  # 有新事件：立即重查
                except asyncio.TimeoutError:
                    ticks_since_query += 1
                    need_query = ticks_since_query >= LIST_FULL_REQUERY_TICKS
                if need_query:
                    snapshot = await _list_snapshot(db)
                    ticks_since_query = 0

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.get("/printers/{printer_id}")
async def sse_printer(printer_id: UUID, db: AsyncSession = Depends(get_db)) -> StreamingResponse:
    """单打印机实时状态 SSE（T1-4：从事件总线订阅，变更驱动）。

    - 首帧：立即查询 DB 推送（与旧实现一致）；
    - 之后：该打印机有新事件时由共享 watcher fan-out payload（≈0.2s 内），
      订阅者按 T1-3 去重条件（``event_id`` 变化 / ``stale`` 翻转）推送；
    - 每 ``PRINTER_STALE_RECHECK_S`` timer 用缓存中的事件纯内存重算新鲜度，
      覆盖 stale 翻转（事件停止后超阈值翻转），不查库。
    """
    async def gen() -> AsyncIterator[str]:
        last_event_id: str | None = None
        last_stale: bool | None = None
        # 订阅前先取最新事件作缓存/首帧基线
        cached = await _latest_event_payload(db, printer_id)
        async with bus.printer_subscription(printer_id) as wake_queue:
            if cached is not None:
                frame, status = _printer_frame(printer_id, cached, _now_utc())
                last_event_id = cached["event_id"]
                last_stale = status.stale
                yield _sse(frame, event="printer")
            while True:
                try:
                    wake = await asyncio.wait_for(wake_queue.get(), timeout=PRINTER_STALE_RECHECK_S)
                    cached = wake  # watcher fan-out 的完整事件 payload
                except asyncio.TimeoutError:
                    pass  # timer tick：用缓存事件重算 stale
                if cached is None:
                    continue  # 无事件：不推送（与旧实现一致）
                frame, status = _printer_frame(printer_id, cached, _now_utc())
                if cached["event_id"] != last_event_id or status.stale != last_stale:
                    last_event_id = cached["event_id"]
                    last_stale = status.stale
                    yield _sse(frame, event="printer")

    return StreamingResponse(gen(), media_type="text/event-stream")
