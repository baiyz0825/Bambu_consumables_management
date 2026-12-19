from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routers import artifact_geometry, brand_prices, camera, cloud, color_mappings, controls, hms, jobs, job_layers, mappings, material_ledger, plate_merger, printer_files, printers, realtime, reports, sculta_parts, spools, stocks, studio, trays
from app.core.gzip import SSESafeGZipMiddleware
from app.db.session import async_session_factory, init_db
from app.schemas.common import Health
from app.services.event_processor import EventProcessor


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    processor = EventProcessor(poll_interval_sec=2.0)
    task = None
    try:
        task = asyncio.create_task(processor.run(async_session_factory))
        yield
    finally:
        processor.stop()
        if task:
            task.cancel()


app = FastAPI(title="Consumables Management API", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 响体 gzip（T3-7a）：层索引 10k 层约 500KB、几何可到数 MB，gzip 后通常
# <100KB / 收敛一个量级；1KB 以下不压（CPU 不划算），压缩级别 6 兼顾
# CPU 与体积。仅对带 Accept-Encoding: gzip 的客户端生效；SSE
# （text/event-stream）必须逐帧直通，不能被 gzip 缓冲。
app.add_middleware(SSESafeGZipMiddleware, minimum_size=1024, compresslevel=6)

app.include_router(printers.router)
app.include_router(printer_files.router)
app.include_router(camera.router)
app.include_router(cloud.router)
app.include_router(spools.router)
app.include_router(stocks.router)
app.include_router(material_ledger.router)
app.include_router(color_mappings.router)
app.include_router(mappings.router)
app.include_router(jobs.router)
app.include_router(brand_prices.router)
app.include_router(reports.router)
app.include_router(realtime.router)
app.include_router(job_layers.router)
app.include_router(trays.router)
app.include_router(plate_merger.router)
app.include_router(artifact_geometry.router)
app.include_router(hms.router)
app.include_router(controls.router)
app.include_router(studio.router)
app.include_router(sculta_parts.router)


@app.get("/health", response_model=Health)
async def health() -> Health:
    return Health(status="ok", time=datetime.now(timezone.utc))


