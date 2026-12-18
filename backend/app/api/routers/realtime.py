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
from app.schemas.realtime import build_realtime_status, compute_freshness


router = APIRouter(prefix="/realtime", tags=["realtime"])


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


@router.get("/printers")
async def sse_printers(db: AsyncSession = Depends(get_db)) -> StreamingResponse:
    async def gen() -> AsyncIterator[str]:
        last: str | None = None
        while True:
            printers = (await db.execute(select(Printer).order_by(Printer.created_at.desc()))).scalars().all()
            events = await _latest_events_by_printer(db)
            printers_payload = []
            for p in printers:
                ev = events.get(p.id)
                # read_at：事件入库时间（created_at，缺省回落 occurred_at）
                read_at = ev.created_at if (ev is not None and ev.created_at) else (ev.occurred_at if ev else None)
                read_at_iso, age_s, stale = compute_freshness(read_at)
                printers_payload.append(
                    {
                        "id": str(p.id),
                        "ip": p.ip,
                        "serial": p.serial,
                        "alias": p.alias,
                        "model": p.model,
                        "status": p.status,
                        "link_used": p.link_used,
                        "last_seen": p.last_seen.isoformat() if p.last_seen else None,
                        # 新鲜度三件套
                        "read_at": read_at_iso,
                        "age_s": age_s,
                        "stale": stale,
                    }
                )
            payload = {
                "ts": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                "printers": printers_payload,
            }
            s = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            if s != last:
                last = s
                yield _sse(payload, event="printers")
            await asyncio.sleep(1.0)

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.get("/printers/{printer_id}")
async def sse_printer(printer_id: UUID, db: AsyncSession = Depends(get_db)) -> StreamingResponse:
    async def gen() -> AsyncIterator[str]:
        last_event_id: str | None = None
        last_stale: bool | None = None
        while True:
            ev = (
                await db.execute(
                    select(NormalizedEvent)
                    .where(NormalizedEvent.printer_id == printer_id)
                    .order_by(NormalizedEvent.occurred_at.desc(), NormalizedEvent.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if ev:
                data = ev.data_json if isinstance(ev.data_json, dict) else {}
                status = build_realtime_status(
                    data,
                    read_at=ev.created_at if ev.created_at else ev.occurred_at,
                    now=_now_utc(),
                )
                if ev.event_id != last_event_id or status.stale != last_stale:
                    last_event_id = ev.event_id
                    last_stale = status.stale
                    frame = {
                        # —— 旧字段（向后兼容，保持原键名）——
                        "printer_id": str(printer_id),
                        "type": ev.type,
                        "event_id": ev.event_id,
                        "occurred_at": ev.occurred_at.isoformat(),
                        "data": data,
                    }
                    # —— T1-3 统一状态字段（顶层扁平展开，含 read_at/age_s/stale）——
                    frame.update(status.model_dump(mode="json"))
                    yield _sse(frame, event="printer")
            await asyncio.sleep(0.5)

    return StreamingResponse(gen(), media_type="text/event-stream")
