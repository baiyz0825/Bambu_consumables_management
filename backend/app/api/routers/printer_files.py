"""打印机文件访问 API（T4-2b）：列表 / 下载 / 删除（两阶段确认）。

端点（挂在既有 ``/printers`` 前缀下）：

- ``GET  /printers/{id}/files?prefix=cache``：列出打印机上的文件
  （``name`` / ``size`` / ``mtime`` / ``type``）；
- ``GET  /printers/{id}/files/content?path=cache/xxx.gcode``：流式下载
  （超过 ``FILE_DOWNLOAD_MAX_MB`` 默认 200MB → 413）；
- ``DELETE /printers/{id}/files?path=...&confirm_token=...``：删除打印机上
  的文件，走 T4-3 两阶段确认（首调返回影响说明 + 确认码，带码执行；
  确认码绑定 printer + delete_file + path）。

错误码约定（与 controls.py 一致）：

- ``400`` 路径不在白名单 / 确认码非法 / 过期 / 已使用 / 与当前请求不匹配；
- ``404`` 打印机不存在，或打印机上不存在该路径；
- ``413`` 文件超过下载大小上限；
- ``502`` FTPS 连接失败 / 认证失败 / 超时 / 其他协议错误（错在上游设备，
  中文原因）。

安全约束：凭据（LAN Access Code）从不进入任何响应、日志或异常消息；
serial / IP 在日志脱敏；同一打印机同时最多 1 个文件操作（进程内锁，
见 :mod:`app.services.printer_files`，多 worker 部署时该保护失效——当前
为单进程部署，可接受）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.db.models.printer import Printer
from app.services import printer_files as pf
from app.services.confirm_token import (
    ConfirmTokenError,
    consume_token,
    issue_confirm_token,
    token_is_used,
    verify_confirm_token,
)

logger = logging.getLogger(__name__)

#: 操作审计（与 controls 的 audit.control 同风格）：只记脱敏标识与结果，
#: 绝不打印 LAN access code。
audit = logging.getLogger("audit.printer_files")

router = APIRouter(prefix="/printers", tags=["printer-files"])

#: 删除类动作键：确认码绑定 printer + 该键 + path 摘要
_DELETE_ACTION = "delete_file"

_DELETE_IMPACT = "删除打印机上的文件不可恢复"


def _pid(printer: Printer) -> str:
    """脱敏的打印机标识（审计日志用）：UUID 前 8 位。"""
    return str(printer.id)[:8]


def _map_files_error(exc: pf.PrinterFilesError) -> HTTPException:
    """PrinterFilesError → HTTP 状态码（中文原因，无凭据）。"""
    status_by_reason = {
        "path": 400,
        "not_found": 404,
        "size": 413,
    }
    return HTTPException(status_code=status_by_reason.get(exc.reason, 502), detail=exc.message)


async def _get_printer(printer_id: UUID, db: AsyncSession) -> Printer:
    printer = await db.get(Printer, printer_id)
    if not printer:
        raise HTTPException(status_code=404, detail="printer not found")
    return printer


@router.get("/{printer_id}/files", response_model=None)
async def list_printer_files(
    printer_id: UUID,
    prefix: str = Query(default="cache", description="目录：仅允许 cache / model / timelapse"),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """列出打印机上的文件（FTPS 列表）。

    返回 ``{"files": [{"name", "size", "mtime", "type"}, ...]}``；mtime 为
    Unix 秒（打印机不带时区，按 GMT 口径）。FTPS 失败 → 502（中文原因）。
    """
    printer = await _get_printer(printer_id, db)

    try:
        rel = pf.normalize_rel_path(prefix)
    except pf.PrinterFilesError as exc:
        raise _map_files_error(exc) from exc

    try:
        with pf.printer_file_lock(str(printer.id)):
            entries = await asyncio.to_thread(_list_dir, printer, rel)
    except pf.PrinterFilesError as exc:
        raise _map_files_error(exc) from exc

    audit.info(
        "printer=%s action=list_files prefix=%s count=%s result=ok",
        _pid(printer),
        rel,
        len(entries),
    )
    return {"printer_id": str(printer.id), "prefix": rel, "count": len(entries), "files": entries}


def _list_dir(printer: Printer, rel: str) -> list[dict]:
    """阻塞侧：连接 → 列目录 → 关闭（调用方放线程池 + 打印机锁内）。"""
    with pf.PrinterFilesClient(printer) as client:
        return client.list_dir(rel)


@router.get("/{printer_id}/files/content", response_model=None)
async def download_printer_file(
    printer_id: UUID,
    path: str = Query(description="白名单内相对路径，如 cache/xxx.gcode"),
    db: AsyncSession = Depends(get_db),
) -> FileResponse:
    """流式下载打印机上的文件。

    先在打印机上做 ``SIZE`` 预检（超 ``FILE_DOWNLOAD_MAX_MB`` → 413），下载
    落临时文件后以附件响应（响应发送完由后台任务删除临时文件）。
    """
    printer = await _get_printer(printer_id, db)

    try:
        rel = pf.normalize_rel_path(path)
    except pf.PrinterFilesError as exc:
        raise _map_files_error(exc) from exc

    suffix = os.path.splitext(rel)[1] or ".bin"
    fd, tmp_name = tempfile.mkstemp(prefix="printer-file-", suffix=suffix)
    os.close(fd)

    try:
        try:
            with pf.printer_file_lock(str(printer.id)):
                await asyncio.to_thread(_download_to_file, printer, rel, tmp_name)
        except pf.PrinterFilesError as exc:
            os.unlink(tmp_name)
            raise _map_files_error(exc) from exc
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - 兜底清理临时文件
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    filename = os.path.basename(rel)
    audit.info("printer=%s action=download_file path=%s result=ok", _pid(printer), rel)
    quoted = quote(filename)
    return FileResponse(
        tmp_name,
        media_type="application/octet-stream",
        headers={
            # 附件名：ASCII 版 + UTF-8 版（中文文件名）
            "Content-Disposition": f"attachment; filename=\"{filename.encode('ascii', 'replace').decode()}\"; filename*=UTF-8''{quoted}"
        },
        background=BackgroundTask(_unlink_quiet, tmp_name),
    )


def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:  # pragma: no cover - 清理失败不影响响应
        pass


def _download_to_file(printer: Printer, rel: str, tmp_path: str) -> None:
    """阻塞侧：连接 → 下载到临时文件 → 关闭（含大小上限，调用方在线程池 + 锁内）。"""
    with pf.PrinterFilesClient(printer) as client:
        with open(tmp_path, "wb") as handle:
            client.download(rel, dest=handle)


@router.delete("/{printer_id}/files", response_model=None)
async def delete_printer_file(
    printer_id: UUID,
    path: str = Query(description="白名单内相对路径，如 cache/xxx.gcode"),
    confirm_token: str | None = Query(default=None, description="两阶段确认码"),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """删除打印机上的文件（破坏性操作，走 T4-3 两阶段确认）。

    首调（无 ``confirm_token``）：**不执行**，返回 ``require_confirm`` 响应体
    —— 含绑定 printer + delete_file + path 的 HMAC 确认码（TTL 120s）与中文
    影响说明；带码二次调用校验通过后才真正执行，执行成功后消费确认码
    （FTPS 失败不烧码，可原地重试）。
    """
    printer = await _get_printer(printer_id, db)

    try:
        rel = pf.normalize_rel_path(path)
    except pf.PrinterFilesError as exc:
        raise _map_files_error(exc) from exc

    params = {"path": rel}

    if not confirm_token or not confirm_token.strip():
        token = issue_confirm_token(printer.id, _DELETE_ACTION, params)
        audit.info(
            "printer=%s action=%s path=%s result=require_confirm",
            _pid(printer),
            _DELETE_ACTION,
            rel,
        )
        return {
            "require_confirm": True,
            "confirm_token": token,
            "action": _DELETE_ACTION,
            "impact": _DELETE_IMPACT,
            "path": rel,
        }

    try:
        verify_confirm_token(confirm_token, printer.id, _DELETE_ACTION, params)
        if token_is_used(confirm_token):
            raise ConfirmTokenError("used", "该确认码已被使用（重放），请重新发起操作")
    except ConfirmTokenError as exc:
        audit.info(
            "printer=%s action=%s path=%s result=token_rejected reason=%s",
            _pid(printer),
            _DELETE_ACTION,
            rel,
            exc.reason,
        )
        raise HTTPException(status_code=400, detail=exc.message) from exc

    try:
        with pf.printer_file_lock(str(printer.id)):
            await asyncio.to_thread(_delete_remote, printer, rel)
    except pf.PrinterFilesError as exc:
        # 执行失败不消费确认码：客户端可在恢复后带同一码重试
        audit.info(
            "printer=%s action=%s path=%s result=delete_failed reason=%s",
            _pid(printer),
            _DELETE_ACTION,
            rel,
            exc.reason,
        )
        raise _map_files_error(exc) from exc

    consume_token(confirm_token)
    audit.info("printer=%s action=%s path=%s result=accepted", _pid(printer), _DELETE_ACTION, rel)
    return {"ok": True, "path": rel, "printer_id": str(printer.id)}


def _delete_remote(printer: Printer, rel: str) -> None:
    """阻塞侧：连接 → 删除 → 关闭（调用方放线程池 + 打印机锁内）。"""
    with pf.PrinterFilesClient(printer) as client:
        client.delete(rel)
