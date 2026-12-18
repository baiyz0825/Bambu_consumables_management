"""当前打印任务与层索引绑定（T2-4，数字孪生）。

``GET /realtime/printers/{printer_id}/job-layers``：读该打印机最新
normalized event 的 ``gcode_file`` / ``subtask_name`` / ``gcode_state``
（查询方式与 ``realtime.py`` 同源，只读），再把当前任务绑定到
``merged_artifacts`` 产物（匹配规则见 :mod:`app.services.job_binding`）。

前端拿着返回的 ``artifact_id`` 再去拉
``/plate-merger/artifacts/{id}/layers`` 与 ``/geometry``（T2-2 / T3-2），
从此不再"按打印机猜最近 5 个产物"。

注意：

- ``gcode_state`` 非打印态时**仍然返回匹配结果**（前端可能要预览
  产物 / 层索引），但 ``state.printing = False`` 如实说明；
- 打印机不存在返回 404；无事件 / 无文件名 / 匹配不上都返回
  ``matched: false`` + ``reason``（HTTP 200，方便前端统一渲染）。
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.api.routers import plate_merger as plate_merger_router
from app.db.models.merged_artifact import MergedArtifact
from app.db.models.normalized_event import NormalizedEvent
from app.db.models.printer import Printer
from app.schemas.realtime import compute_freshness
from app.services.job_binding import match_artifact

router = APIRouter(prefix="/realtime", tags=["realtime"])

#: 视为「正在打印」的 gcode_state 集合（PAUSE 也在打，只是暂停）
PRINTING_STATES = {"RUNNING", "PAUSE", "SLICING", "PREPARE"}


def _str_field(data: dict, key: str) -> str | None:
    value = data.get(key)
    return value if isinstance(value, str) and value.strip() else None


@router.get("/printers/{printer_id}/job-layers")
async def get_printer_job_layers(printer_id: UUID, db: AsyncSession = Depends(get_db)) -> dict:
    """把该打印机当前打印任务绑定到合盘产物（含层索引 / 几何入口 URL）。"""
    printer = await db.get(Printer, printer_id)
    if printer is None:
        raise HTTPException(status_code=404, detail="打印机不存在")

    # 最新一条 normalized event：与 realtime.sse_printer 同源查询（只读）
    ev = (
        await db.execute(
            select(NormalizedEvent)
            .where(NormalizedEvent.printer_id == printer_id)
            .order_by(NormalizedEvent.occurred_at.desc(), NormalizedEvent.id.desc())
            .limit(1)
        )
    ).scalars().first()

    data = ev.data_json if ev is not None and isinstance(ev.data_json, dict) else {}
    gcode_file = _str_field(data, "gcode_file")
    subtask_name = _str_field(data, "subtask_name")
    gcode_state = _str_field(data, "gcode_state")
    stage = _str_field(data, "stage")

    # 新鲜度三件套（与 realtime 一致）
    read_at = ev.created_at if (ev is not None and ev.created_at) else (ev.occurred_at if ev else None)
    read_at_iso, age_s, stale = compute_freshness(read_at)

    state_info = {
        "gcode_state": gcode_state,
        "printing": gcode_state in PRINTING_STATES if gcode_state else False,
        "stage": stage,
        "read_at": read_at_iso,
        "age_s": age_s,
        "stale": stale,
    }
    base: dict = {
        "printer_id": str(printer_id),
        "gcode_file": gcode_file,
        "subtask_name": subtask_name,
        "state": state_info,
    }

    if not gcode_file and not subtask_name:
        return {
            **base,
            "matched": False,
            "artifact_id": None,
            "reason": "当前打印任务没有 gcode_file / subtask_name，无法绑定产物",
        }

    # 产物记录按创建时间倒序（同名时最新者优先，job_binding 内部还有裁决）
    artifacts = (
        await db.execute(
            select(MergedArtifact).order_by(MergedArtifact.created_at.desc(), MergedArtifact.id.desc())
        )
    ).scalars().all()

    binding = match_artifact(
        gcode_file,
        subtask_name,
        [
            {
                "id": item.id,
                "file_name": item.file_name,
                "sources": item.sources_json,
                "printer_id": item.printer_id,
                "created_at": item.created_at,
            }
            for item in artifacts
        ],
        printer_id=str(printer_id),
    )
    if not binding["matched"]:
        return {**base, **binding}

    artifact = next((item for item in artifacts if str(item.id) == binding["artifact_id"]), None)
    if artifact is None:  # pragma: no cover - 防御：匹配结果必来自本列表
        return {**base, **binding}

    file_exists = (plate_merger_router._OUTPUT_DIR / artifact.file_name).is_file()  # noqa: SLF001 - 同源只读引用

    return {
        **base,
        "matched": True,
        "artifact_id": str(artifact.id),
        "match_basis": binding["match_basis"],
        "confidence": binding["confidence"],
        "artifact": {
            "id": str(artifact.id),
            "file_name": artifact.file_name,
            "file_size": artifact.file_size,
            "md5": artifact.md5,
            "plate_count": artifact.plate_count,
            "total_time_s": artifact.total_time_s,
            "total_weight_g": artifact.total_weight_g,
            "status": artifact.status,
            "printer_id": str(artifact.printer_id) if artifact.printer_id else None,
            "dispatched_at": artifact.dispatched_at.isoformat() if artifact.dispatched_at else None,
            "created_at": artifact.created_at.isoformat() if artifact.created_at else None,
            "exists": file_exists,
        },
        "plate_count": artifact.plate_count,
        # T2-2 / T3-2 的层索引与几何入口：前端直接按此 URL 拉取
        "layers_url": f"/plate-merger/artifacts/{artifact.id}/layers",
        "geometry_url": f"/plate-merger/artifacts/{artifact.id}/geometry",
        "reason": None,
    }
