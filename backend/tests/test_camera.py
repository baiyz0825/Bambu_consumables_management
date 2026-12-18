"""打印机摄像头接入（T4-1）的测试。

覆盖三层：

- **服务层**（``app.services.camera``）：SOI/EOI 帧切分纯函数（多帧拼接、
  半帧截断、SOI 前有垃圾字节）、``read_frame`` 流式缓冲消费、认证被拒
  识别（reason=auth）、超时 / 连接失败 / 流中断的中文错误分类、TLS context
  开关（insecure 默认 / CERT_REQUIRED）、上下文管理器关闭、凭据解密失败
  与凭据不进任何错误消息、serial/IP 脱敏、同打印机进程内互斥锁；
- **API 层**（``/printers/{id}/camera/*``）：单帧 200（image/jpeg 字节）/
  404（打印机不存在）/ 502（连接失败）/ ``CAMERA_ENABLED=false`` → 404
  （明确「未启用」文案）；MJPEG 流（multipart/x-mixed-replace 边界 + 两帧
  后随流中断结束、未启用 → 404）；响应里绝无凭据；
- **注册**：``app.main`` 已挂 camera 路由。

摄像头用假 socket（monkeypatch ``camera._open_connection``）模拟：不碰
真实打印机与网络。真机不可用（与 T0-2 相同），认证头格式等真实路径项
见任务 🧪 清单。不依赖 pytest-asyncio：协程用 ``asyncio.run`` 驱动。
"""

from __future__ import annotations

import asyncio
import socket
import ssl
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.api.routers import camera as camera_router
from app.core.config import settings
from app.core.crypto import encrypt_str
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base
from app.db.models.printer import Printer
from app.services import camera as cam

#: 测试用 LAN Access Code（绝不希望它出现在任何错误消息 / 响应里）
ACCESS_CODE = "12345678"


def jpeg_frame(index: int) -> bytes:
    """合成一帧 JPEG（SOI + payload + EOI）。"""
    return b"\xff\xd8" + f"camera-frame-{index}".encode() + b"\xff\xd9"


# ---------------------------------------------------------------------------
# 假 socket：模拟拓竹摄像头 TLS 流（认证头 → JPEG 帧序列）
# ---------------------------------------------------------------------------


class FakeSocket:
    """假 TLS socket：recv 按预置分块吐字节，耗尽后 EOF（b""）。"""

    def __init__(
        self,
        chunks: list[bytes] | None = None,
        recv_error: Exception | None = None,
    ) -> None:
        self.chunks: list[bytes] = list(chunks or [])
        self.recv_error = recv_error
        self.sent: list[bytes] = []
        self.closed = False
        self.timeouts: list[float | None] = []

    def settimeout(self, value: float | None) -> None:
        self.timeouts.append(value)

    def sendall(self, data: bytes) -> None:
        self.sent.append(bytes(data))

    def recv(self, _size: int) -> bytes:
        if self.recv_error:
            raise self.recv_error
        if not self.chunks:
            return b""
        return self.chunks.pop(0)

    def close(self) -> None:
        self.closed = True


class FakeConnectionFactory:
    """记录每次连接的 context，并按脚本吐 FakeSocket（monkeypatch 目标）。"""

    def __init__(self, sockets: list[FakeSocket] | None = None) -> None:
        self.contexts: list[ssl.SSLContext] = []
        self.hosts: list[str] = []
        self.ports: list[int] = []
        self._sockets = list(sockets or [])
        self.default_error: Exception | None = None

    def __call__(self, host: str, port: int, timeout: float, context: ssl.SSLContext) -> FakeSocket:
        self.contexts.append(context)
        self.hosts.append(host)
        self.ports.append(port)
        if self.default_error:
            raise self.default_error
        if self._sockets:
            return self._sockets.pop(0)
        raise AssertionError("FakeConnectionFactory: 预置 socket 用尽")

    def used_sockets(self) -> list[FakeSocket]:
        return [s for s in self._sockets]


class _PrinterStub:
    """轻量 Printer 替身（服务层单测用，绕开 ORM）。"""

    def __init__(self, *, bad_code: bool = False) -> None:
        self.id = uuid4()
        self.ip = "192.168.1.77"
        self.serial = "SERIAL-T41"
        self.lan_access_code_enc = "not-a-valid-fernet" if bad_code else None


def make_service_printer(*, bad_code: bool = False) -> Any:
    stub = _PrinterStub(bad_code=bad_code)
    if not bad_code:
        stub.lan_access_code_enc = encrypt_str(settings.app_secret_key, ACCESS_CODE)
    return stub


def _patch_connection(monkeypatch: pytest.MonkeyPatch, factory: FakeConnectionFactory) -> None:
    monkeypatch.setattr(cam, "_open_connection", factory)


# ---------------------------------------------------------------------------
# 纯函数：帧切分 / 认证被拒识别
# ---------------------------------------------------------------------------


class TestFrameExtraction:
    def test_single_complete_frame(self) -> None:
        frame = jpeg_frame(0)
        result = cam._extract_frame(frame)
        assert result == (frame, b"")

    def test_two_frames_back_to_back(self) -> None:
        f0, f1 = jpeg_frame(0), jpeg_frame(1)
        result = cam._extract_frame(f0 + f1)
        assert result == (f0, f1)

    def test_half_frame_truncated_returns_none(self) -> None:
        half = jpeg_frame(0)[:6]  # 有 SOI 无 EOI
        assert cam._extract_frame(half) is None

    def test_no_soi_returns_none(self) -> None:
        assert cam._extract_frame(b"\x00\x01\x02") is None

    def test_garbage_before_soi_is_skipped(self) -> None:
        f0 = jpeg_frame(0)
        result = cam._extract_frame(b"junk-header" + f0)
        assert result == (f0, b"")

    def test_eoi_inside_payload_does_not_confuse_split(self) -> None:
        # payload 里含 FFD9 字节（好 JPEG 不会，但保证解析按「SOI 后第一个
        # EOI」的口径，与真实固件行为一致时无碍）
        buffer = b"\xff\xd8" + b"\xff\xd9" + b"\xff\xd9"
        result = cam._extract_frame(buffer)
        assert result == (b"\xff\xd8\xff\xd9", b"\xff\xd9")

    def test_auth_reject_markers(self) -> None:
        assert cam.looks_like_auth_reject(b"401 Unauthorized")
        assert cam.looks_like_auth_reject(b"403 Forbidden")
        assert not cam.looks_like_auth_reject(jpeg_frame(0))
        assert not cam.looks_like_auth_reject(b"HTTP/1.1 200 OK")


# ---------------------------------------------------------------------------
# 服务层：CameraClient / grab_frame
# ---------------------------------------------------------------------------


class TestCameraClient:
    def test_grab_frame_single_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        f0, f1 = jpeg_frame(0), jpeg_frame(1)
        sock = FakeSocket(chunks=[f0[:5], f0[5:] + f1])
        factory = FakeConnectionFactory([sock])
        _patch_connection(monkeypatch, factory)

        printer = make_service_printer()
        frame = cam.grab_frame(printer)

        assert frame == f0
        # 认证头：模板替换了 user/code/serial，且凭据只发往 socket（不出现在错误里）
        assert len(sock.sent) == 1
        assert b"user=bblp" in sock.sent[0]
        assert ACCESS_CODE.encode() in sock.sent[0]
        assert b"SERIAL-T41" in sock.sent[0]
        # 短连接模式：用完即断
        assert sock.closed
        assert factory.hosts == ["192.168.1.77"]
        assert factory.ports == [6000]

    def test_insecure_tls_context_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        factory = FakeConnectionFactory([FakeSocket(chunks=[jpeg_frame(0)])])
        _patch_connection(monkeypatch, factory)

        cam.grab_frame(make_service_printer())

        assert factory.contexts and factory.contexts[0].verify_mode == ssl.CERT_NONE

    def test_secure_tls_context_when_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMERA_ALLOW_INSECURE_TLS", "false")
        factory = FakeConnectionFactory([FakeSocket(chunks=[jpeg_frame(0)])])
        _patch_connection(monkeypatch, factory)

        cam.grab_frame(make_service_printer())

        assert factory.contexts and factory.contexts[0].verify_mode == ssl.CERT_REQUIRED

    def test_timeout_maps_to_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sock = FakeSocket(recv_error=socket.timeout("timed out"))
        _patch_connection(monkeypatch, FakeConnectionFactory([sock]))

        with pytest.raises(cam.CameraError) as excinfo:
            cam.grab_frame(make_service_printer())
        assert excinfo.value.reason == "timeout"
        assert "超时" in excinfo.value.message

    def test_connect_refused_maps_to_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        factory = FakeConnectionFactory()
        factory.default_error = ConnectionRefusedError()
        _patch_connection(monkeypatch, factory)

        with pytest.raises(cam.CameraError) as excinfo:
            cam.grab_frame(make_service_printer())
        assert excinfo.value.reason == "connect"
        assert "连接失败" in excinfo.value.message

    def test_dns_failure_maps_to_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        factory = FakeConnectionFactory()
        factory.default_error = socket.gaierror("no dns")
        _patch_connection(monkeypatch, factory)

        with pytest.raises(cam.CameraError) as excinfo:
            cam.grab_frame(make_service_printer())
        assert excinfo.value.reason == "connect"

    def test_tls_handshake_failure_maps_to_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        factory = FakeConnectionFactory()
        factory.default_error = ssl.SSLError("bad cert")
        _patch_connection(monkeypatch, factory)

        with pytest.raises(cam.CameraError) as excinfo:
            cam.grab_frame(make_service_printer())
        assert excinfo.value.reason == "connect"
        assert "TLS" in excinfo.value.message

    def test_auth_reject_maps_to_auth(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sock = FakeSocket(chunks=[b"401 Unauthorized\n"])
        _patch_connection(monkeypatch, FakeConnectionFactory([sock]))

        with pytest.raises(cam.CameraError) as excinfo:
            cam.grab_frame(make_service_printer())
        assert excinfo.value.reason == "auth"
        assert "认证失败" in excinfo.value.message
        # 凭据绝不进错误消息
        assert ACCESS_CODE not in excinfo.value.message

    def test_eof_before_frame_maps_to_stream(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sock = FakeSocket(chunks=[b"\xff\xd8\x12"])  # 半帧后断开
        _patch_connection(monkeypatch, FakeConnectionFactory([sock]))

        with pytest.raises(cam.CameraError) as excinfo:
            cam.grab_frame(make_service_printer())
        assert excinfo.value.reason == "stream"

    def test_reset_during_read_maps_to_stream(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sock = FakeSocket(recv_error=ConnectionResetError())
        _patch_connection(monkeypatch, FakeConnectionFactory([sock]))

        with pytest.raises(cam.CameraError) as excinfo:
            cam.grab_frame(make_service_printer())
        assert excinfo.value.reason == "stream"
        assert "中断" in excinfo.value.message

    def test_connect_send_failure_closes_socket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sock = FakeSocket()

        def sendall_fail(self_data: bytes) -> None:  # noqa: ARG001
            raise ConnectionResetError()

        sock.sendall = sendall_fail  # type: ignore[method-assign]
        _patch_connection(monkeypatch, FakeConnectionFactory([sock]))

        with pytest.raises(cam.CameraError) as excinfo:
            cam.grab_frame(make_service_printer())
        # sendall 发生在连接阶段 → 归为 connect（文案不区分到流阶段）
        assert excinfo.value.reason == "connect"
        assert sock.closed

    def test_bad_access_code_maps_to_credentials(self) -> None:
        printer = make_service_printer(bad_code=True)
        with pytest.raises(cam.CameraError) as excinfo:
            cam.grab_frame(printer)
        assert excinfo.value.reason == "credentials"
        assert "解密" in excinfo.value.message

    def test_no_connection_without_with_statement(self, monkeypatch: pytest.MonkeyPatch) -> None:
        factory = FakeConnectionFactory()
        _patch_connection(monkeypatch, factory)
        client = cam.CameraClient(make_service_printer())

        with pytest.raises(cam.CameraError) as excinfo:
            client.read_frame()
        assert excinfo.value.reason == "connect"

    def test_read_frame_consumes_multiple_frames(self, monkeypatch: pytest.MonkeyPatch) -> None:
        f0, f1, f2 = jpeg_frame(0), jpeg_frame(1), jpeg_frame(2)
        sock = FakeSocket(chunks=[b"junk" + f0[:4], f0[4:] + f1, f2])
        _patch_connection(monkeypatch, FakeConnectionFactory([sock]))

        printer = make_service_printer()
        with cam.CameraClient(printer, timeout_s=2.0) as client:
            assert client.read_frame() == f0
            assert client.read_frame() == f1
            assert client.read_frame() == f2
        assert sock.closed

    def test_read_frame_empty_printer_without_frame_then_eof(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sock = FakeSocket()  # 直接 EOF：一帧都没有
        _patch_connection(monkeypatch, FakeConnectionFactory([sock]))

        with pytest.raises(cam.CameraError) as excinfo:
            cam.grab_frame(make_service_printer())
        assert excinfo.value.reason == "stream"

    def test_camera_lock_mutual_exclusion(self) -> None:
        with cam.printer_camera_lock("printer-1"):
            # 持锁期间：同打印机底层锁非阻塞获取失败（互斥；acquire False 不
            # 要 release——threading.Lock 无属主，多 release 会破坏状态），
            # 不同打印机不受影响
            with cam._locks_guard:
                underlying = cam._printer_locks["printer-1"]
            assert underlying.acquire(blocking=False) is False
            with cam.printer_camera_lock("printer-2"):
                pass
        # 释放后可重新获取
        assert underlying.acquire(blocking=False) is True
        underlying.release()

    def test_mask_serial_and_ip(self) -> None:
        assert cam._mask_serial("SERIAL-T41") == "SERI****41"
        assert cam._mask_ip("192.168.1.77") == "192.168.*.*"

    def test_env_parsers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMERA_TIMEOUT_S", "9")
        monkeypatch.setenv("CAMERA_MAX_FPS", "5")
        assert cam.camera_timeout_s() == 9.0
        assert cam.camera_max_fps() == 5.0
        monkeypatch.setenv("CAMERA_TIMEOUT_S", "0")
        monkeypatch.setenv("CAMERA_MAX_FPS", "-1")
        assert cam.camera_timeout_s() == cam.DEFAULT_CAMERA_TIMEOUT_S
        assert cam.camera_max_fps() == cam.DEFAULT_CAMERA_MAX_FPS

    def test_enabled_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMERA_ENABLED", "false")
        assert cam.camera_enabled() is False
        monkeypatch.setenv("CAMERA_ENABLED", "true")
        assert cam.camera_enabled() is True
        monkeypatch.delenv("CAMERA_ENABLED", raising=False)
        assert cam.camera_enabled() is True

    def test_auth_template_override_requires_placeholders(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMERA_AUTH_TEMPLATE", "not-a-template")
        assert cam.camera_auth_template() == cam.DEFAULT_AUTH_TEMPLATE
        custom = "{user}|{code}|{serial}\r\n"
        monkeypatch.setenv("CAMERA_AUTH_TEMPLATE", custom)
        assert cam.camera_auth_template() == custom


# ---------------------------------------------------------------------------
# API 层
# ---------------------------------------------------------------------------


def _make_engine() -> Any:
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


def _seed_printer(engine: Any, *, serial: str = "SERIAL-T41") -> str:
    async def _run() -> str:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        async with maker() as session:
            printer = Printer(
                ip="192.168.1.77",
                serial=serial,
                alias="T4-1 测试机",
                model="A1",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
                status="online",
                link_used="lan",
            )
            session.add(printer)
            await session.commit()
            return str(printer.id)

    return asyncio.run(_run())


def _make_client(engine: Any) -> TestClient:
    app = FastAPI()
    app.include_router(camera_router.router)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _override_db() -> Any:
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


class TestApiCameraFrame:
    def test_frame_200_jpeg(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        f0 = jpeg_frame(0)
        factory = FakeConnectionFactory([FakeSocket(chunks=[f0])])
        _patch_connection(monkeypatch, factory)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/camera/frame")

        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/jpeg"
        assert resp.content == f0
        assert factory.ports == [6000]
        # 响应里绝无凭据
        assert ACCESS_CODE not in resp.text

    def test_frame_404_unknown_printer(self) -> None:
        engine = _make_engine()
        _seed_printer(engine)
        client = _make_client(engine)

        resp = client.get(f"/printers/{uuid4()}/camera/frame")

        assert resp.status_code == 404

    def test_frame_502_connect_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        factory = FakeConnectionFactory()
        factory.default_error = ConnectionRefusedError()
        _patch_connection(monkeypatch, factory)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/camera/frame")

        assert resp.status_code == 502
        assert "连接失败" in resp.json()["detail"]
        assert ACCESS_CODE not in resp.text

    def test_frame_502_auth_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        sock = FakeSocket(chunks=[b"401 Unauthorized"])
        _patch_connection(monkeypatch, FakeConnectionFactory([sock]))
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/camera/frame")

        assert resp.status_code == 502
        assert "认证失败" in resp.json()["detail"]
        assert ACCESS_CODE not in resp.text

    def test_frame_404_when_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        monkeypatch.setenv("CAMERA_ENABLED", "false")
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/camera/frame")

        assert resp.status_code == 404
        assert "未启用" in resp.json()["detail"]

    def test_frame_502_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        sock = FakeSocket(recv_error=socket.timeout())
        _patch_connection(monkeypatch, FakeConnectionFactory([sock]))
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/camera/frame")

        assert resp.status_code == 502
        assert "超时" in resp.json()["detail"]


class TestApiCameraStream:
    def test_stream_multipart_two_frames_then_stops(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        f0, f1 = jpeg_frame(0), jpeg_frame(1)
        # 每帧独立短连接：两个连接各吐一帧，第三个连接 EOF → 流结束
        factory = FakeConnectionFactory(
            [FakeSocket(chunks=[f0]), FakeSocket(chunks=[f1]), FakeSocket()]
        )
        _patch_connection(monkeypatch, factory)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/camera/stream")

        assert resp.status_code == 200
        assert "multipart/x-mixed-replace" in resp.headers["content-type"]
        assert "boundary=frame" in resp.headers["content-type"]
        body = resp.content
        assert f"--frame".encode() in body
        assert f0 in body
        assert f1 in body
        assert "Content-Type: image/jpeg".encode() in body

    def test_stream_404_when_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        monkeypatch.setenv("CAMERA_ENABLED", "false")
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/camera/stream")

        assert resp.status_code == 404
        assert "未启用" in resp.json()["detail"]

    def test_stream_404_unknown_printer(self) -> None:
        engine = _make_engine()
        _seed_printer(engine)
        client = _make_client(engine)

        resp = client.get(f"/printers/{uuid4()}/camera/stream")

        assert resp.status_code == 404

    def test_stream_fails_fast_on_first_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        factory = FakeConnectionFactory()
        factory.default_error = ConnectionRefusedError()
        _patch_connection(monkeypatch, factory)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/camera/stream")

        # 失败立即结束流：返回 200 但 body 为空（不进入错误刷屏循环）
        assert resp.status_code == 200
        assert resp.content == b""


class TestMainRegistration:
    def test_camera_routes_registered(self) -> None:
        from app.main import app

        paths = {getattr(route, "path", "") for route in app.routes}
        assert "/printers/{printer_id}/camera/frame" in paths
        assert "/printers/{printer_id}/camera/stream" in paths
