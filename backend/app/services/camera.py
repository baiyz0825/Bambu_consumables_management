"""打印机摄像头接入客户端（T4-1a）。

拓竹 A1/P1 系列打印机在局域网 **6000 端口** 提供 TLS 摄像头流（用户名
``bblp``，密码是 LAN Access Code，自签证书）。A1/P1 不是 RTSP，而是
私有 TCP 帧协议：

1. 连接建立后发送 80 字节认证包：小端 ``<IIII`` 的
   ``(0x40, 0x3000, 0, 0)`` + 32 字节用户名 + 32 字节访问码（NUL 补齐）；
2. 服务器随后持续推送视频帧：每帧由 16 字节小端帧头
   ``(size, itrack, flags, reserved)`` 和紧随其后的 ``size`` 字节 JPEG
   （``FF D8 ... FF D9``）组成。

该二进制握手与帧格式已按 A1 真机（2026-12-19）核验，替换了早期未验证的
HTTP 文本认证占位实现。

**当前采用「短连接取一帧」模式**：连接 → 发认证 → 读到第一个完整 JPEG
→ 断开。理由：并发多客户端长连打印机 6000 端口可能引发固件异常（保守
策略），且单帧模式在 2fps 的 UI 刷新下重连开销可接受。持续流模式仅在
真机验证单帧模式可行后作为可选扩展（见 :meth:`CameraClient.read_frame`
可循环调用来消费多帧，协议侧已按流式缓冲实现，为持续流留好接口）。

TLS 会话 / 凭据处理风格与 :mod:`app.services.printer_files` 一致：

- 自签证书默认跳过校验（env ``CAMERA_ALLOW_INSECURE_TLS`` 默认 true）；
- 凭据绝不进日志 / 异常消息 / 响应；serial / IP 在日志脱敏（同款
  ``_mask_serial`` / ``_mask_ip``，直接复制保持口径一致）；
- 同一打印机同时最多 1 个摄像头连接（进程内锁，见
  :func:`printer_camera_lock`；多 worker 部署该保护失效——当前单进程
  部署，可接受）。
"""

from __future__ import annotations

import logging
import os
import socket
import ssl
import struct
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from app.core.config import settings
from app.core.crypto import decrypt_str
from app.core.lru import env_float, env_int

__all__ = [
    "AUTH_PACKET_SIZE",
    "CAMERA_PORT",
    "CAMERA_USER",
    "DEFAULT_CAMERA_MAX_FPS",
    "DEFAULT_CAMERA_TIMEOUT_S",
    "FRAME_HEADER_SIZE",
    "MAX_FRAME_BYTES",
    "CameraClient",
    "CameraError",
    "build_auth_packet",
    "camera_allow_insecure_tls",
    "camera_enabled",
    "camera_max_fps",
    "camera_timeout_s",
    "grab_frame",
    "printer_camera_lock",
]

logger = logging.getLogger(__name__)

#: 拓竹打印机摄像头固定端口（TLS，非 RTSP 554）
CAMERA_PORT: int = 6000

#: 摄像头用户名（实机结论：固定 bblp，密码是 LAN Access Code）
CAMERA_USER: str = "bblp"

#: 默认取帧整体超时（秒），env ``CAMERA_TIMEOUT_S`` 可覆盖
DEFAULT_CAMERA_TIMEOUT_S: float = 5.0

#: MJPEG 流默认帧率上限（fps），env ``CAMERA_MAX_FPS`` 可覆盖
DEFAULT_CAMERA_MAX_FPS: float = 2.0

#: 局域网自签证书：默认跳过校验（风格同 printer_files 的 FTPS_ALLOW_INSECURE_TLS）
DEFAULT_ALLOW_INSECURE_TLS: bool = True

#: 功能开关默认值（env ``CAMERA_ENABLED`` 可关）
DEFAULT_CAMERA_ENABLED: bool = True

#: 认证包固定长度：16 字节头 + 32 字节用户名 + 32 字节访问码
AUTH_PACKET_SIZE: int = 80

#: 视频帧头固定长度：4 个小端 uint32（size / itrack / flags / reserved）
FRAME_HEADER_SIZE: int = 16

#: 单帧 JPEG 最大允许长度，防止畸形帧头触发无界缓冲
MAX_FRAME_BYTES: int = 16 * 1024 * 1024

#: 认证被拒的可识别响应前缀（大小写不敏感；服务器直接断流时归为 stream）
_AUTH_REJECT_PREFIXES: tuple[bytes, ...] = (
    b"401",
    b"403",
    b"unauthorized",
    b"invalid",
    b"auth",
)


def camera_enabled() -> bool:
    """读 env ``CAMERA_ENABLED``（默认 true）；非法值回退默认。"""
    raw = os.environ.get("CAMERA_ENABLED")
    if raw is None or not raw.strip():
        return DEFAULT_CAMERA_ENABLED
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def camera_allow_insecure_tls() -> bool:
    """读 env ``CAMERA_ALLOW_INSECURE_TLS``（默认 true）；非法值回退默认。"""
    raw = os.environ.get("CAMERA_ALLOW_INSECURE_TLS")
    if raw is None or not raw.strip():
        return DEFAULT_ALLOW_INSECURE_TLS
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def camera_timeout_s() -> float:
    """读 env ``CAMERA_TIMEOUT_S``（秒）；非正数回退默认。"""
    raw = env_float("CAMERA_TIMEOUT_S", DEFAULT_CAMERA_TIMEOUT_S)
    return raw if raw > 0 else DEFAULT_CAMERA_TIMEOUT_S


def camera_max_fps() -> float:
    """MJPEG 流帧率上限（fps），env ``CAMERA_MAX_FPS``；非正数回退默认。"""
    raw = env_float("CAMERA_MAX_FPS", DEFAULT_CAMERA_MAX_FPS)
    return raw if raw > 0 else DEFAULT_CAMERA_MAX_FPS


# ---------------------------------------------------------------------------
# 错误类型：reason 供 API 层映射 HTTP 状态码（同 printer_files 风格）
# ---------------------------------------------------------------------------


class CameraError(Exception):
    """摄像头取帧失败。

    :param reason: 机器可读原因，供 API 层映射状态码：

        - ``credentials`` 访问码解密失败（密钥不匹配）→ 502；
        - ``connect``    连接失败（不在线 / 网络不可达）→ 502；
        - ``auth``       认证失败（LAN 访问码不对）→ 502；
        - ``timeout``    连接或等帧超时 → 502；
        - ``stream``     流中断 / 服务器在推帧前断开 → 502。

    ``message`` 是面向用户的中文文案，**绝不包含** LAN Access Code。
    """

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        self.message = message
        super().__init__(message)


def build_auth_packet(user: str, code: str) -> bytes:
    """构造拓竹 A1/P1 摄像头 80 字节认证包（凭据绝不进入日志/异常消息）。"""
    user_bytes = (user or "").encode("utf-8")
    code_bytes = (code or "").encode("utf-8")
    if not user_bytes or not code_bytes:
        raise CameraError("credentials", "摄像头用户名或访问码为空")
    if len(user_bytes) > 32 or len(code_bytes) > 32:
        raise CameraError("credentials", "摄像头用户名或访问码长度异常")
    return (
        struct.pack("<IIII", 0x40, 0x3000, 0, 0)
        + user_bytes.ljust(32, b"\x00")
        + code_bytes.ljust(32, b"\x00")
    )


# ---------------------------------------------------------------------------
# 日志脱敏（复制自 printer_files.py，保持口径一致）
# ---------------------------------------------------------------------------


def _mask_serial(serial: str) -> str:
    s = serial or "?"
    if len(s) <= 6:
        return s[:2] + "****"
    return s[:4] + "****" + s[-2:]


def _mask_ip(ip: str) -> str:
    parts = (ip or "?").split(".")
    if len(parts) == 4:
        return ".".join(parts[:2] + ["*", "*"])
    return "*.*.*.*"


# ---------------------------------------------------------------------------
# 同一打印机的进程内互斥锁（避免并发连 6000 端口引发固件异常）
# ---------------------------------------------------------------------------

_locks_guard = threading.Lock()
_printer_locks: dict[str, threading.Lock] = {}


@contextmanager
def printer_camera_lock(printer_id: str) -> Iterator[None]:
    """同一打印机同时最多 1 个摄像头连接（进程内锁）。

    局限：只在单进程内有效；多 worker 部署需换分布式锁（当前单进程部署）。
    """
    with _locks_guard:
        lock = _printer_locks.setdefault(str(printer_id), threading.Lock())
    with lock:
        yield


# ---------------------------------------------------------------------------
# 连接与帧解析
# ---------------------------------------------------------------------------


def _build_tls_context() -> ssl.SSLContext:
    """按 env 开关构造 TLS context（自签证书默认跳过校验）。"""
    if camera_allow_insecure_tls():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        context.set_ciphers("DEFAULT:@SECLEVEL=1")
        return context
    return ssl.create_default_context()


def _open_connection(host: str, port: int, timeout: float, context: ssl.SSLContext) -> Any:
    """建立 TCP 连接并立即做 TLS 握手（模块级工厂：测试 monkeypatch 点）。"""
    raw = socket.create_connection((host, port), timeout)
    wrapped = context.wrap_socket(raw)
    wrapped.settimeout(timeout)
    return wrapped


def _classify_socket_exc(exc: Exception, stage: str) -> CameraError:
    """socket/SSL 异常统一分类（中文文案，不回显凭据）。

    :param stage: ``connect``（连接/握手阶段）或 ``io``（收发/取帧阶段）。
    """
    if stage == "connect":
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return CameraError("timeout", "摄像头连接超时（打印机不在线或网络不通）")
        if isinstance(exc, socket.gaierror):
            return CameraError("connect", "摄像头连接失败：主机名或地址无法解析")
        if isinstance(exc, (ConnectionRefusedError, ConnectionResetError, BrokenPipeError)):
            return CameraError("connect", "摄像头连接失败：打印机拒绝连接（可能不在线）")
        if isinstance(exc, ssl.SSLError):
            return CameraError("connect", "摄像头连接失败：TLS 握手失败（自签证书或协议不兼容）")
        if isinstance(exc, OSError):
            return CameraError("connect", f"摄像头连接失败：{type(exc).__name__}")
        return CameraError("connect", f"摄像头连接失败：{type(exc).__name__}")
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return CameraError("timeout", "摄像头读取画面超时")
    if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
        return CameraError("stream", "摄像头连接被打印机中断")
    if isinstance(exc, ssl.SSLError):
        return CameraError("stream", "摄像头 TLS 连接中断")
    if isinstance(exc, OSError):
        return CameraError("stream", f"摄像头连接中断：{type(exc).__name__}")
    return CameraError("stream", f"摄像头读取失败：{type(exc).__name__}")


def _extract_frame(buffer: bytes) -> tuple[bytes, bytes] | None:
    """从二进制流缓冲里切出第一个完整 JPEG 帧。

    帧格式：16 字节小端帧头 ``(size, itrack, flags, reserved)`` + ``size``
    字节 JPEG。返回 ``(jpeg, 剩余缓冲)``；字节不足返回 ``None``；帧长度
    非法或帧体不是 JPEG 时抛 :class:`CameraError`（reason=stream）。
    """
    if len(buffer) < FRAME_HEADER_SIZE:
        return None
    size, _itrack, _flags, _reserved = struct.unpack_from("<IIII", buffer, 0)
    if size <= 0 or size > MAX_FRAME_BYTES:
        raise CameraError("stream", "摄像头帧头异常（帧长度无效）")
    frame_end = FRAME_HEADER_SIZE + size
    if len(buffer) < frame_end:
        return None
    frame = buffer[FRAME_HEADER_SIZE:frame_end]
    if not frame.startswith(b"\xff\xd8"):
        raise CameraError("stream", "摄像头返回的数据不是 JPEG 帧")
    return frame, buffer[frame_end:]


def looks_like_auth_reject(chunk: bytes) -> bool:
    """首个响应块是否像「认证被拒」（纯函数，测试直接覆盖）。"""
    head = (chunk or b"")[:32].lower()
    return any(head.startswith(prefix) for prefix in _AUTH_REJECT_PREFIXES)


class CameraClient:
    """打印机摄像头客户端（上下文管理器，退出保证连接关闭）。

    用法（单帧模式）::

        with CameraClient(printer) as client:
            frame = client.read_frame()

    持续流（可选扩展，真机验证单帧可行后再启用)::

        with CameraClient(printer) as client:
            while True:
                frame = client.read_frame(timeout=2.0)

    ``printer`` 是 ``Printer`` ORM 对象（``ip`` / ``serial`` /
    ``lan_access_code_enc``）；LAN Access Code 在构造时解密，只存在于
    内存，不进日志。
    """

    def __init__(self, printer: Any, *, timeout_s: float | None = None) -> None:
        self._host: str = printer.ip
        self._serial: str = printer.serial
        self._timeout = float(timeout_s) if timeout_s is not None else camera_timeout_s()
        try:
            self._access_code: str = decrypt_str(settings.app_secret_key, printer.lan_access_code_enc)
        except Exception as exc:  # noqa: BLE001 - 解密失败不回显密文/凭据
            raise CameraError(
                "credentials", "打印机 LAN 访问码解密失败，请重新编辑打印机的访问码"
            ) from exc
        self._sock: Any | None = None
        self._buf: bytes = b""

    # -- 上下文管理 ---------------------------------------------------------

    def __enter__(self) -> "CameraClient":
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            sock.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响结果
            pass

    # -- 连接与认证 ---------------------------------------------------------

    def _auth_request(self) -> bytes:
        """构造 80 字节二进制认证包。"""
        return build_auth_packet(CAMERA_USER, self._access_code)

    def connect(self) -> None:
        """建立 TLS 连接并发送认证头。失败统一抛 :class:`CameraError`。"""
        if self._sock is not None:
            return
        context = _build_tls_context()
        sock: Any | None = None
        try:
            auth = self._auth_request()
            sock = _open_connection(self._host, CAMERA_PORT, self._timeout, context)
            sock.sendall(auth)
        except CameraError:
            if sock is not None:
                try:
                    sock.close()
                except Exception:  # noqa: BLE001
                    pass
            raise
        except Exception as exc:  # noqa: BLE001 - 统一映射
            if sock is not None:
                try:
                    sock.close()
                except Exception:  # noqa: BLE001
                    pass
            raise _classify_socket_exc(exc, "connect") from exc
        self._sock = sock
        logger.info(
            "camera connected host=%s serial=%s",
            _mask_ip(self._host),
            _mask_serial(self._serial),
        )

    def _require_sock(self) -> Any:
        if self._sock is None:
            raise CameraError("connect", "摄像头连接尚未建立（请用 with 语句使用客户端）")
        return self._sock

    # -- 取帧 ---------------------------------------------------------------

    def read_frame(self, timeout: float | None = None) -> bytes:
        """读流直到凑出一个完整 JPEG 帧，返回帧字节。

        缓冲按 16 字节帧头 + JPEG 长度切分；调用方可循环调用消费多帧。
        超时 / 流中断 / 认证被拒分别映射不同 reason（见 :class:`CameraError`）。
        """
        sock = self._require_sock()
        deadline = time.monotonic() + (float(timeout) if timeout is not None else self._timeout)
        while True:
            extracted = _extract_frame(self._buf)
            if extracted is not None:
                frame, self._buf = extracted
                return frame

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CameraError("timeout", "摄像头等待画面超时（打印机未推流）")
            try:
                sock.settimeout(remaining)
                chunk = sock.recv(64 * 1024)
            except Exception as exc:  # noqa: BLE001 - 统一映射
                raise _classify_socket_exc(exc, "io") from exc
            if not chunk:
                raise CameraError("stream", "摄像头连接被中断（服务器在推送完整帧前断开）")
            # 认证被拒识别：仅看流首块（认证失败时服务器可能回文本而非二进制帧）
            if not self._buf and looks_like_auth_reject(chunk):
                raise CameraError("auth", "摄像头认证失败：LAN 访问码不正确")
            self._buf = self._buf + chunk


def grab_frame(printer: Any, *, timeout_s: float | None = None) -> bytes:
    """便捷封装：锁内「连接 → 抓一帧 → 断开」（API 单帧端点用）。"""
    with printer_camera_lock(str(printer.id)):
        with CameraClient(printer, timeout_s=timeout_s) as client:
            return client.read_frame()
