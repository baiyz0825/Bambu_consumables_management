"""Bambu Studio 预设同步 API（T4-6，数字孪生）。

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
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services import studio_sync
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


# ---------------------------------------------------------------------------
# 两阶段确认闸门（无 printer 维度，绑定键固定为 "studio"）
# ---------------------------------------------------------------------------

#: 确认码绑定的主体（本组端点没有打印机，用固定占位）
_STUDIO_SUBJECT = "studio"
#: 恢复动作的确认码 action 键
_RESTORE_ACTION = "studio_restore"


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

    try:
        verify_confirm_token(confirm_token, _STUDIO_SUBJECT, _RESTORE_ACTION, params)
        if token_is_used(confirm_token):
            raise ConfirmTokenError("used", "该确认码已被使用（重放），请重新发起操作")
    except ConfirmTokenError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return None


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
