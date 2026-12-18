"""Bambu Studio 预设同步与校准回写 API（T4-6 / T7-4，数字孪生）。

分层说明：**业务逻辑全部在** ``app.services.studio_sync``（目录定位 /
路径安全 / 备份轮转 / 冲突检测），本文件只做参数接收、错误映射与
两阶段确认闸门，不重复实现任何文件操作。

错误码约定（与 ``controls.py`` / ``plate_merger.py`` 口径一致）：

- ``503`` 配置目录 / 账号目录缺失（服务端环境问题，统一中文提示）；
- ``404`` 预设或备份不存在；
- ``422`` 类别 / 名称非法、预设正文不是有效 JSON；
- ``400`` 恢复的确认码非法 / 过期 / 已使用 / 与当前请求不匹配（T4-3 两阶段）；
- ``500`` 本地文件读写失败（``io_failed``，磁盘权限等，理论上不应发生）。

两阶段确认（T4-6c × T4-3）：``POST /studio/presets/restore`` 是覆盖写操作，
首调**不执行**，返回 ``require_confirm`` + HMAC 确认码（绑定
``studio|studio_restore|category/name/backup 摘要``）+ 中文影响说明；
带码二次调用校验通过才恢复，确认码执行成功后消费（单次使用）。
``backup`` 是只读复制，不走确认闸门。

校准写回（T7-4）：

- ``GET  /studio/calibrations``：按预设查询校准写回历史；
- ``POST /studio/calibrations/write``：白名单字段写回（两阶段确认，
  action=``studio_calibration_write``，写前强制备份，成功后写入校准记录）；
- ``POST /studio/calibrations/{id}/rollback``：按记录回滚（两阶段确认，
  action=``studio_calibration_rollback``，回滚前自动快照）。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.studio_calibration import StudioCalibration
from app.db.session import get_session
from app.services import studio_sync
from app.services import studio_calibration as calibration_service
from app.services.confirm_token import (
    ConfirmTokenError,
    consume_token,
    issue_confirm_token,
    token_is_used,
    verify_confirm_token,
)
from app.services.studio_sync import StudioSyncError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/studio", tags=["studio"])

#: StudioSyncError.reason → HTTP 状态码
_STATUS_BY_REASON: dict[str, int] = {
    "config_dir_not_found": 503,
    "account_not_found": 503,
    "invalid_category": 422,
    "invalid_name": 422,
    "invalid_preset": 422,
    "preset_not_found": 404,
    "backup_not_found": 404,
    "io_failed": 500,
    "invalid_calibration_field": 422,
    "invalid_calibration_value": 422,
    "invalid_calibration_type": 422,
    "invalid_calibration_note": 422,
    "write_locked": 409,
    "preset_conflict": 409,
    "calibration_not_found": 404,
    "already_rolled_back": 409,
}


def _map_error(exc: StudioSyncError) -> HTTPException:
    """服务层异常 → HTTPException（未知 reason 兜底 500）。"""
    status = _STATUS_BY_REASON.get(exc.reason, 500)
    return HTTPException(status_code=status, detail=exc.message)


class BackupIn(BaseModel):
    """备份请求体：类别 + 预设名。"""

    category: str = Field(min_length=1, max_length=32, description="filament/print/machine/printer")
    name: str = Field(min_length=1, max_length=200, description="预设名（可带 .json 后缀）")


class RestoreIn(BaseModel):
    """恢复请求体：类别 + 预设名 + 备份文件名（+ 二次调用的确认码）。"""

    category: str = Field(min_length=1, max_length=32, description="filament/print/machine/printer")
    name: str = Field(min_length=1, max_length=200, description="预设名（可带 .json 后缀）")
    backup: str = Field(min_length=1, max_length=300, description="备份文件名（备份目录内的纯文件名）")
    confirm_token: str | None = Field(default=None, max_length=200, description="二次调用携带的确认码")


class CalibrationWriteIn(BaseModel):
    """校准结果写回请求（校准字段白名单与范围由服务层校验）。"""

    category: str = Field(default="filament", min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=200, description="耗材预设名")
    calibration_type: str | None = Field(
        default=None, max_length=32, description="temperature/flow/pressure_advance/combined/other"
    )
    values: dict[str, float] = Field(default_factory=dict, description="字段名 → 校准数值")
    note: str | None = Field(
        default=None, max_length=calibration_service.MAX_NOTE_LENGTH, description="可选备注"
    )
    expected_mtime: float | None = Field(
        default=None, ge=0, description="前端看到的预设 mtime（乐观并发校验）"
    )
    confirm_token: str | None = Field(default=None, max_length=200, description="二次调用携带的确认码")


class CalibrationRollbackIn(BaseModel):
    """校准记录回滚请求（二次调用携带确认码）。"""

    confirm_token: str | None = Field(default=None, max_length=200)


# ---------------------------------------------------------------------------
# 两阶段确认闸门（无 printer 维度，绑定键固定为 "studio"）
# ---------------------------------------------------------------------------

#: 确认码绑定的主体（本组端点没有打印机，用固定占位）
_STUDIO_SUBJECT = "studio"
#: 恢复动作的确认码 action 键
_RESTORE_ACTION = "studio_restore"
#: 校准写回 / 回滚动作的确认码 action 键
_CALIBRATION_WRITE_ACTION = "studio_calibration_write"
_CALIBRATION_ROLLBACK_ACTION = "studio_calibration_rollback"


def _verify_confirm_token(
    confirm_token: str, action: str, params: Mapping[str, Any]
) -> None:
    """校验确认码绑定 / TTL / 重放；失败统一 400，成功返回 None。"""
    try:
        verify_confirm_token(confirm_token, _STUDIO_SUBJECT, action, params)
        if token_is_used(confirm_token):
            raise ConfirmTokenError("used", "该确认码已被使用（重放），请重新发起操作")
    except ConfirmTokenError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc


def _restore_confirm_gate(
    params: Mapping[str, Any], confirm_token: str | None
) -> dict[str, Any] | None:
    """恢复操作的两阶段闸门（语义对齐 ``controls.py`` 的 ``_confirm_gate``）。

    - 首调（无确认码）：返回 ``require_confirm`` 响应体（确认码 + 影响说明）；
    - 带码二次调用：校验绑定 / TTL / 重放，失败一律 400；通过返回 ``None``。
      确认码只在**执行成功后**由调用方消费。
    """
    if confirm_token is None or not confirm_token.strip():
        token = issue_confirm_token(_STUDIO_SUBJECT, _RESTORE_ACTION, params)
        return {
            "require_confirm": True,
            "confirm_token": token,
            "action": _RESTORE_ACTION,
            "impact": (
                f"将用备份覆盖预设「{params.get('name')}」：恢复前会自动做一份"
                "「恢复前快照」，但恢复后 Studio 中该预设的当前内容将被替换。"
            ),
            "would_category": params.get("category"),
            "would_preset": params.get("name"),
            "would_backup": params.get("backup"),
            "hint": "确认码 2 分钟内有效；恢复前会自动快照，可再次回滚。",
        }

    _verify_confirm_token(confirm_token, _RESTORE_ACTION, params)
    return None


def _calibration_write_params(payload: CalibrationWriteIn) -> dict[str, Any]:
    """稳定的确认码绑定参数（与落库/写入值口径一致）。"""
    values = {key: float(value) for key, value in payload.values.items()}
    note = payload.note.strip() if isinstance(payload.note, str) else payload.note
    return {
        "category": payload.category,
        "name": payload.name,
        "calibration_type": payload.calibration_type,
        "values": values,
        "note": note or None,
        "expected_mtime": (
            float(payload.expected_mtime) if payload.expected_mtime is not None else None
        ),
    }


def _serialize_calibration(record: StudioCalibration) -> dict[str, Any]:
    """ORM 校准记录 → API 响应（前后值、备份、回滚状态）。"""
    return {
        "id": str(record.id),
        "category": record.category,
        "preset_name": record.preset_name,
        "preset_file": record.preset_file,
        "calibration_type": record.calibration_type,
        "calibration_type_label": calibration_service.CALIBRATION_TYPE_LABELS.get(
            record.calibration_type, record.calibration_type
        ),
        "before": record.before_json or {},
        "after": record.after_json or {},
        "backup_file": record.backup_file,
        "preset_mtime": record.preset_mtime,
        "note": record.note,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "rolled_back": record.rolled_back_at is not None,
        "rolled_back_at": record.rolled_back_at.isoformat() if record.rolled_back_at else None,
        "rollback_snapshot_file": record.rollback_snapshot_file,
    }


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------


@router.get("/status")
def get_status() -> dict:
    """配置目录是否找到 + 账号 + 各类别预置数量（不抛 503，始终 200）。"""
    return studio_sync.studio_status()


@router.get("/presets")
def list_presets(category: str) -> dict:
    """列出某类别下的用户预设（名称 / 文件名 / mtime / 大小）。"""
    try:
        items = studio_sync.list_presets(category)
    except StudioSyncError as exc:
        raise _map_error(exc) from exc
    return {"category": category, "presets": items}


@router.get("/presets/content")
def read_preset(category: str, name: str) -> dict:
    """读取一个预设的完整 JSON 内容（前端只预览前 N 个键）。"""
    try:
        return studio_sync.read_preset(category, name)
    except StudioSyncError as exc:
        raise _map_error(exc) from exc


@router.get("/presets/changed")
def check_changed(category: str, name: str, since_mtime: float | None = None) -> dict:
    """冲突检测（前端轮询）：mtime 是否变化 + 是否被 Studio 外部修改过。"""
    try:
        return studio_sync.check_preset_changed(category, name, since_mtime)
    except StudioSyncError as exc:
        raise _map_error(exc) from exc


@router.get("/presets/backups")
def list_backups(category: str, name: str) -> dict:
    """列出某预设的可用备份（新→旧）。"""
    try:
        return studio_sync.list_backups(category, name)
    except StudioSyncError as exc:
        raise _map_error(exc) from exc


@router.post("/presets/backup")
def backup_preset(payload: BackupIn) -> dict:
    """备份一个预设（只读复制到应用数据目录，超量自动轮转）。"""
    try:
        return studio_sync.backup_preset(payload.category, payload.name)
    except StudioSyncError as exc:
        raise _map_error(exc) from exc


@router.post("/presets/restore")
def restore_preset(payload: RestoreIn) -> dict:
    """从备份恢复一个预设（两阶段：首调返回确认码，带码才执行）。"""
    params = {
        "category": payload.category,
        "name": payload.name,
        "backup": payload.backup,
    }
    gate = _restore_confirm_gate(params, payload.confirm_token)
    if gate is not None:
        return gate
    try:
        result = studio_sync.restore_preset(payload.category, payload.name, payload.backup)
    except StudioSyncError as exc:
        raise _map_error(exc) from exc
    if payload.confirm_token:
        consume_token(payload.confirm_token)  # 执行成功后才消费（预检拒绝不烧码）
    return result


# ---------------------------------------------------------------------------
# 校准结果写回（T7-4）
# ---------------------------------------------------------------------------


@router.get("/calibrations")
async def list_calibrations(
    category: str | None = None,
    name: str | None = None,
    limit: int = 50,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """查询校准写回历史（按时间倒序，可按类别 / 预设过滤）。"""
    bounded_limit = max(1, min(int(limit), 200))
    stmt = select(StudioCalibration)
    if category:
        stmt = stmt.where(StudioCalibration.category == category)
    if name:
        try:
            clean_name = studio_sync.validate_preset_name(name)
        except StudioSyncError as exc:
            raise _map_error(exc) from exc
        stmt = stmt.where(StudioCalibration.preset_name == clean_name)
    stmt = (
        stmt.order_by(StudioCalibration.created_at.desc(), StudioCalibration.id.desc())
        .limit(bounded_limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return {"calibrations": [_serialize_calibration(row) for row in rows]}


@router.post("/calibrations/write")
async def write_calibration(
    payload: CalibrationWriteIn,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """把校准结果写回耗材预设（两阶段：首调返回确认码，带码才执行）。"""
    params = _calibration_write_params(payload)
    token = (payload.confirm_token or "").strip()

    if not token:
        try:
            preview = await asyncio.to_thread(
                calibration_service.preview_calibration_write,
                payload.category,
                payload.name,
                payload.values,
                calibration_type=payload.calibration_type,
                expected_mtime=payload.expected_mtime,
            )
        except StudioSyncError as exc:
            raise _map_error(exc) from exc
        confirm_token = issue_confirm_token(
            _STUDIO_SUBJECT, _CALIBRATION_WRITE_ACTION, params
        )
        type_label = calibration_service.CALIBRATION_TYPE_LABELS.get(
            preview["calibration_type"], preview["calibration_type"]
        )
        return {
            "require_confirm": True,
            "confirm_token": confirm_token,
            "action": _CALIBRATION_WRITE_ACTION,
            "impact": (
                f"将把 {len(preview['changes'])} 个校准字段写回耗材预设「{preview['name']}」；"
                "写回前会自动备份，写回后需在 Bambu Studio 中重新加载预设才会生效。"
            ),
            "would_category": payload.category,
            "would_preset": preview["name"],
            "would_calibration_type": type_label,
            "would_changes": calibration_service.format_changes_text(preview["changes"]),
            "would_note": params["note"] or "—",
            "preview": preview,
            "hint": "确认码 2 分钟内有效；写回前自动备份，可在校准记录中回滚。",
        }

    _verify_confirm_token(token, _CALIBRATION_WRITE_ACTION, params)
    try:
        result = await asyncio.to_thread(
            calibration_service.write_calibration,
            payload.category,
            payload.name,
            payload.values,
            calibration_type=payload.calibration_type,
            note=payload.note,
            expected_mtime=payload.expected_mtime,
        )
    except StudioSyncError as exc:
        raise _map_error(exc) from exc

    record = StudioCalibration(
        category=result["category"],
        preset_name=result["name"],
        preset_file=result["preset_file"],
        calibration_type=result["calibration_type"],
        before_json=result["before"],
        after_json=result["after"],
        backup_file=result["backup_file"],
        preset_mtime=result["preset_mtime"],
        note=result["note"],
    )
    session.add(record)
    await session.commit()
    await session.refresh(record)
    consume_token(token)  # 执行成功后才消费（预检拒绝不烧码）
    return {
        **result,
        "calibration_id": str(record.id),
        "recorded_at": record.created_at.isoformat() if record.created_at else None,
        "rolled_back": False,
    }


@router.post("/calibrations/{calibration_id}/rollback")
async def rollback_calibration(
    calibration_id: UUID,
    payload: CalibrationRollbackIn,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """按校准记录回滚预设（两阶段：首调返回确认码，带码才恢复备份）。"""
    record = await session.get(StudioCalibration, calibration_id)
    if record is None:
        raise HTTPException(status_code=404, detail="校准记录不存在")
    if record.rolled_back_at is not None:
        raise HTTPException(status_code=409, detail="该校准记录已回滚，无需重复操作")

    params = {"calibration_id": str(calibration_id)}
    token = (payload.confirm_token or "").strip()
    if not token:
        confirm_token = issue_confirm_token(
            _STUDIO_SUBJECT, _CALIBRATION_ROLLBACK_ACTION, params
        )
        return {
            "require_confirm": True,
            "confirm_token": confirm_token,
            "action": _CALIBRATION_ROLLBACK_ACTION,
            "impact": (
                f"将用备份 {record.backup_file} 把耗材预设「{record.preset_name}」恢复到本次校准前的状态；"
                "若 Studio 之后又手动修改过该预设，这些改动会被覆盖（回滚前会自动生成快照）。"
            ),
            "would_calibration_id": str(calibration_id),
            "would_preset": record.preset_name,
            "would_backup": record.backup_file,
            "hint": "确认码 2 分钟内有效；回滚前会自动快照，可再次恢复。",
        }

    _verify_confirm_token(token, _CALIBRATION_ROLLBACK_ACTION, params)
    record = await session.get(StudioCalibration, calibration_id)
    if record is None:
        raise HTTPException(status_code=404, detail="校准记录不存在")
    if record.rolled_back_at is not None:
        raise HTTPException(status_code=409, detail="该校准记录已回滚，无需重复操作")

    try:
        result = await asyncio.to_thread(
            calibration_service.rollback_calibration,
            record.category,
            record.preset_name,
            record.backup_file,
        )
    except StudioSyncError as exc:
        raise _map_error(exc) from exc

    record.rolled_back_at = datetime.now(timezone.utc)
    record.rollback_snapshot_file = result.get("snapshot")
    await session.commit()
    await session.refresh(record)
    consume_token(token)
    return {
        **result,
        "calibration_id": str(record.id),
        "rolled_back": True,
        "rolled_back_at": record.rolled_back_at.isoformat(),
        "rollback_snapshot_file": record.rollback_snapshot_file,
    }
