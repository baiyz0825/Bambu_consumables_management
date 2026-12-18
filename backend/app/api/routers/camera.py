"""打印机摄像头 API（T4-1b）：单帧 + MJPEG 流。

端点（挂在既有 ``/printers`` 前缀下）：

- ``GET /printers/{id}/camera/frame``：单帧 JPEG
  （``Response(bytes, media_type="image/jpeg")``；整体超时 env
  ``CAMERA_TIMEOUT_S`` 默认 5s）；
- ``GET /printers/{id}/camera/stream``：MJPEG 流
  （``multipart/x-mixed-replace``；fps 上限 env ``CAMERA_MAX_FPS`` 默认
  2，每帧独立短连接抓取，客户端断开即停止，取帧失败立即结束流——前端
  降级到单帧轮询模式）。

错误码约定（与 printer_files/controls 一致）：

- ``404`` 打印机不存在；或 env ``CAMERA_ENABLED=false``（明确文案
  「摄像头功能未启用」，不是「不存在」的误报）；
- ``502`` 摄像头不可达 / 认证失败 / 超时 / 流中断（错在上游设备，中文原因）。

安全约束：凭据（LAN Access Code）从不进入任何响应、日志或异常消息；
serial / IP 在日志脱敏；同一打印机同时最多 1 个摄像头连接（进程内锁，
见 :mod:`app.services.camera`，多 worker 部署时该保护失效——当前单进程
部署，可接受）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.db.models.printer import Printer
from app.services import camera as cam

logger = logging.getLogger(__name__)

#: 操作审计（与 printer_files 的 audit.printer_files 同风格）：只记脱敏
#: 标识（UUID 前 8 位）与结果，绝不打印 LAN access code / IP / serial。
audit = logging.getLogger("audit.camera")

router = APIRouter(prefix="/printers", tags=["printer-camera"])

#: MJPEG 边界标记
_BOUNDARY = "frame"


def _pid(printer: Printer) -> str:
    """脱敏的打印机标识（审计日志用）：UUID 前 8 位。"""
    return str(printer.id)[:8]


def _map_camera_error(exc: cam.CameraError) -> HTTPException:
    """CameraError → HTTP 状态码（中文原因，无凭据）。"""
    return HTTPException(status_code=502, detail=exc.message)


async def _get_printer(printer_id: UUID, db: AsyncSession) -> Printer:
    printer = await db.get(Printer, printer_id)
    if not printer:
        raise HTTPException(status_code=404, detail="printer not found")
    return printer


def _require_camera_enabled() -> None:
    if not cam.camera_enabled():
        raise HTTPException(status_code=404, detail="摄像头功能未启用（CAMERA_ENABLED=false）")


@router.get("/{printer_id}/camera/frame", response_class=Response)
async def get_camera_frame(
    printer_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """抓取打印机摄像头单帧 JPEG。

    短连接模式：连接 → 认证 → 读第一个完整 JPEG → 断开（同一打印机进程
    内互斥，见 :func:`app.services.camera.printer_camera_lock`）。失败
    → 502（中文原因）；``CAMERA_ENABLED=false`` → 404。
    """
    _require_camera_enabled()
    printer = await _get_printer(printer_id, db)

    try:
        frame = await asyncio.to_thread(cam.grab_frame, printer)
    except cam.CameraError as exc:
        audit.info("printer=%s action=frame result=failed reason=%s", _pid(printer), exc.reason)
        raise _map_camera_error(exc) from exc

    audit.info("printer=%s action=frame result=ok bytes=%s", _pid(printer), len(frame))
    return Response(content=frame, media_type="image/jpeg")


def _mjpeg_part(frame: bytes) -> bytes:
    """按 multipart/x-mixed-replace 规则拼一帧（纯函数，测试直接覆盖）。"""
    header = (
        f"--{_BOUNDARY}\r\n"
        "Content-Type: image/jpeg\r\n"
        f"Content-Length: {len(frame)}\r\n\r\n"
    ).encode("ascii")
    return header + frame + b"\r\n"


def _mjpeg_stream(printer: Printer) -> "StreamingResponse":
    """MJPEG 流响应：每帧独立短连接抓取，客户端断开即停止。"""

    def _generate():
        interval = 1.0 / cam.camera_max_fps()
        while True:
            started = time.monotonic()
            try:
                frame = cam.grab_frame(printer)
            except cam.CameraError as exc:
                audit.info(
                    "printer=%s action=stream result=failed reason=%s", _pid(printer), exc.reason
                )
                # 失败立即结束流：前端 <img> onError 降级到单帧轮询模式
                return
            except Exception:  # noqa: BLE001 - 兜底：同样结束流不刷错误循环
                return
            yield _mjpeg_part(frame)
            elapsed = time.monotonic() - started
            pause = interval - elapsed
            if pause > 0:
                time.sleep(pause)

    return StreamingResponse(
        _generate(),
        media_type=f"multipart/x-mixed-replace; boundary={_BOUNDARY}",
    )


@router.get("/{printer_id}/camera/stream", response_class=StreamingResponse)
async def get_camera_stream(
    printer_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """MJPEG 实时流（``multipart/x-mixed-replace``）。

    每帧独立短连接抓取（fps 上限 ``CAMERA_MAX_FPS`` 默认 2）；客户端断开
    时生成器被关闭即停止抓取；任一帧失败立即结束流。
    """
    _require_camera_enabled()
    printer = await _get_printer(printer_id, db)
    audit.info("printer=%s action=stream result=open", _pid(printer))
    return _mjpeg_stream(printer)
