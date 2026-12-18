"""SSE 轻量事件总线（T1-4：SSE 推送优化）。

设计（Q2 轻量方案：不引入 Postgres LISTEN/NOTIFY、不加 Redis）：

- **每打印机一个共享 watcher**：仅当该打印机有 SSE 订阅者时启动，
  最后一个订阅者断开后取消（不泄漏任务）。watcher 以
  ``settings.sse_watch_interval_s``（默认 0.2s，环境变量
  ``SSE_WATCH_INTERVAL_S`` 覆盖）高频轮询"该打印机最新 normalized event
  的 max(id)"（轻量查询，不取 payload）。发现新 id 时才取一次完整事件，
  fan-out 给该打印机的所有订阅连接。
- **订阅者侧去重不变**：推送条件仍按 T1-3 口径——``event_id`` 变化或
  ``stale`` 翻转。stale 翻转按秒重算（订阅者侧 1s timer，纯内存计算，
  不查库）。
- **列表端点**：一个共享的"任一打印机变化"watcher（同样仅在有订阅者时
  运行），轮询全局 ``max(id)``；列表订阅者收到变化信号后才重查 DB，
  每 1s timer 仅在内存里按缓存快照重算新鲜度；另每 5s 兜底全量重查，
  覆盖 printer 表自身字段变化（status/last_seen 等）。

负载对比（M 个列表连接、N 个单打印机连接、事件写入速率 R）：
- 旧实现：``2M + 2N`` 次查询/秒，恒定，与有无变化无关；
- 新实现：watcher 合计 ``≈(M>0 + 活跃打印机数) * 5`` 次轻量查询/秒，
  订阅者仅在事件变化或 stale 翻转时做 0~1 次查询/次。

单进程内使用（backend 与 collector 是两个进程，collector 写库由本进程
的 watcher 轮询感知，跨进程无共享内存依赖）。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

from app.core.config import settings
from app.db.models.normalized_event import NormalizedEvent

logger = logging.getLogger(__name__)


class PrinterEventBus:
    """按打印机分组的 SSE 订阅注册表 + 每打印机共享轮询 watcher。

    Args:
        session_factory: 生成独立短会话的 ``async_sessionmaker``；缺省用
            应用级 ``app.db.session.async_session_factory``（生产/本地运行），
            测试注入内存库工厂。
        interval_s: watcher 轮询间隔（秒）；缺省取 ``settings.sse_watch_interval_s``。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        interval_s: float | None = None,
    ) -> None:
        if session_factory is None:
            from app.db.session import async_session_factory as _default_factory

            session_factory = _default_factory
        self._session_factory = session_factory
        self._interval_s = (
            interval_s if interval_s is not None else settings.sse_watch_interval_s
        )
        # printer_id -> 该打印机的订阅队列集合
        self._subs: dict[UUID, set[asyncio.Queue]] = {}
        # printer_id -> watcher 任务（该打印机有订阅者时存在）
        self._watchers: dict[UUID, asyncio.Task] = {}
        # "任一打印机变化"订阅队列集合 + 对应全局 watcher
        self._any_subs: set[asyncio.Queue] = set()
        self._any_watcher: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # 订阅 API
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def printer_subscription(self, printer_id: UUID) -> AsyncIterator[asyncio.Queue]:
        """订阅单台打印机的 normalized event 推送。

        首个订阅者启动该打印机的 watcher；最后一个订阅者退出时取消并移除
        watcher（``StreamingResponse`` 在客户端断开时会 ``aclose()`` 生成器，
        ``finally`` 保证可靠触发，不泄漏任务）。

        Yields:
            ``asyncio.Queue``：fan-out 目标。元素为事件 payload dict
            （键：``event_id/type/occurred_at/data/read_at``）。
        """
        queue: asyncio.Queue = asyncio.Queue()
        subs = self._subs.setdefault(printer_id, set())
        subs.add(queue)
        if len(subs) == 1:
            self._watchers[printer_id] = asyncio.create_task(
                self._watch_printer(printer_id),
                name=f"event-bus-watch-{printer_id}",
            )
        try:
            yield queue
        finally:
            subs.discard(queue)
            if not subs:
                self._subs.pop(printer_id, None)
                task = self._watchers.pop(printer_id, None)
                if task is not None:
                    task.cancel()

    @asynccontextmanager
    async def any_subscription(self) -> AsyncIterator[asyncio.Queue]:
        """订阅"任一打印机出现新 normalized event"信号（列表端点用）。

        Yields:
            ``asyncio.Queue``：收到信号（payload 为 ``{"global_max_id": int}``）
            表示有新事件入库，订阅者应重查 DB。
        """
        queue: asyncio.Queue = asyncio.Queue()
        self._any_subs.add(queue)
        if self._any_watcher is None or self._any_watcher.done():
            self._any_watcher = asyncio.create_task(
                self._watch_any(), name="event-bus-watch-any"
            )
        try:
            yield queue
        finally:
            self._any_subs.discard(queue)
            if not self._any_subs:
                task = self._any_watcher
                self._any_watcher = None
                if task is not None:
                    task.cancel()

    # ------------------------------------------------------------------
    # 观测点（测试/运维用）
    # ------------------------------------------------------------------

    def watcher_count(self) -> int:
        """当前存活的每打印机 watcher 数量。"""
        return len(self._watchers)

    def any_watcher_running(self) -> bool:
        """全局 watcher 是否在运行。"""
        return self._any_watcher is not None and not self._any_watcher.done()

    def get_watcher(self, printer_id: UUID) -> asyncio.Task | None:
        """返回指定打印机的 watcher 任务（无则 None），供测试断言取消。"""
        return self._watchers.get(printer_id)

    def subscriber_count(self, printer_id: UUID) -> int:
        return len(self._subs.get(printer_id, ()))

    # ------------------------------------------------------------------
    # watcher 实现
    # ------------------------------------------------------------------

    async def _watch_printer(self, printer_id: UUID) -> None:
        """单打印机 watcher：轮询 max(id)，变化时取全量事件并 fan-out。"""
        interval = self._interval_s
        logger.info("event bus watcher started (printer=%s)", printer_id)
        try:
            # 以订阅时刻的最新 id 为基线：订阅者的首帧由其自身 DB 查询给出，
            # watcher 不重复推送旧事件。
            last_id = await self._latest_id(printer_id)
            while True:
                await asyncio.sleep(interval)
                try:
                    latest_id = await self._latest_id(printer_id)
                    if latest_id is None or latest_id == last_id:
                        continue  # 无事件 / 重复版本：不推送
                    last_id = latest_id
                    payload = await self._fetch_event(latest_id)
                    if payload is None:
                        continue
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # DB 短暂不可用等：退避一个间隔后重试，watcher 不退出
                    logger.exception(
                        "event bus watcher poll failed (printer=%s)", printer_id
                    )
                    continue
                for queue in tuple(self._subs.get(printer_id, ())):
                    queue.put_nowait(payload)
        except asyncio.CancelledError:
            logger.info("event bus watcher cancelled (printer=%s)", printer_id)
            raise
        finally:
            logger.info("event bus watcher stopped (printer=%s)", printer_id)

    async def _watch_any(self) -> None:
        """全局 watcher：任一打印机有新事件即广播信号（不取 payload）。"""
        interval = self._interval_s
        logger.info("event bus any-watcher started")
        try:
            last_id = await self._global_max_id()
            while True:
                await asyncio.sleep(interval)
                try:
                    latest_id = await self._global_max_id()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("event bus any-watcher poll failed")
                    continue
                if latest_id is None or latest_id == last_id:
                    continue
                last_id = latest_id
                for queue in tuple(self._any_subs):
                    queue.put_nowait({"global_max_id": latest_id})
        except asyncio.CancelledError:
            logger.info("event bus any-watcher cancelled")
            raise
        finally:
            logger.info("event bus any-watcher stopped")

    # ------------------------------------------------------------------
    # 轻量查询（每次调用使用独立短会话，不占用请求级 session）
    # ------------------------------------------------------------------

    async def _latest_id(self, printer_id: UUID) -> int | None:
        """该打印机最新 normalized event 的自增 id（max(id)），无事件为 None。"""
        async with self._session_factory() as session:
            return (
                await session.execute(
                    select(func.max(NormalizedEvent.id)).where(
                        NormalizedEvent.printer_id == printer_id
                    )
                )
            ).scalar_one_or_none()

    async def _global_max_id(self) -> int | None:
        """全表最新 normalized event 的自增 id，空表为 None。"""
        async with self._session_factory() as session:
            return (
                await session.execute(select(func.max(NormalizedEvent.id)))
            ).scalar_one_or_none()

    async def _fetch_event(self, event_pk: int) -> dict | None:
        """按主键取完整事件，映射为 fan-out payload（``read_at`` 取
        ``created_at``，缺省回落 ``occurred_at``，与 T1-3 口径一致）。"""
        async with self._session_factory() as session:
            ev = (
                await session.execute(
                    select(NormalizedEvent).where(NormalizedEvent.id == event_pk)
                )
            ).scalars().first()
        if ev is None:
            return None
        return {
            "event_id": ev.event_id,
            "type": ev.type,
            "occurred_at": ev.occurred_at,
            "data": ev.data_json if isinstance(ev.data_json, dict) else {},
            "read_at": ev.created_at if ev.created_at else ev.occurred_at,
        }
